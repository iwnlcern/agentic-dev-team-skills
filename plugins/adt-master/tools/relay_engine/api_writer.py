"""One worker owns every served ledger and runs both transaction modes.

A job that ends its own transaction produces an indeterminate outcome.
In that case even KeyboardInterrupt or SystemExit is returned as its value,
not propagated: ending the writer's transaction is a defect of the job.
The caller must reconcile that outcome rather than assume failure.

A queued hook that raises withdraws its job before the worker starts it.
An asynchronous exception in the calling thread while it waits for an outcome
leaves the job running to its own outcome without telling that caller.
A same-key retry reconciles through the session receipt in that case.
"""

from dataclasses import asdict, dataclass, field, replace
import json
import os
import queue
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Protocol, TypeVar

from relay_engine import approvals, restore_cancel, store_create, store_layout, store_steps, strings


def _commit_sender(conn, transaction=None) -> None:
    approvals.commit(conn, transaction=transaction)


@dataclass(frozen=True)
class JobOutcome:
    commit: bool
    value: object
    indeterminate: bool = False
    fault: str | None = None
    records: object | None = None


@dataclass(frozen=True)
class AbandonedWork:
    kind: Literal['job', 'stop_void', 'read']
    form: Literal['worker', 'declared', 'callee', 'read']
    job_id: str
    project_ids: tuple[str, ...]
    files: tuple[str, ...]
    outcome: Literal['not_committed', 'not_yet_known', 'read_left_running']


@dataclass(frozen=True)
class StopRecord:
    runtime_instance_id: str
    written_at: str
    abandoned: tuple[AbandonedWork, ...]


@dataclass(frozen=True)
class StopReport:
    abandoned: tuple[AbandonedWork, ...]
    record: StopRecord | None
    record_path: str | None
    record_error: str | None


def read_stop_records(root) -> tuple[StopRecord, ...]:
    records = []
    for path in sorted((Path(root) / 'writer').glob('stop-*.json')):
        try:
            record = _read_stop_record(path)
        except FileNotFoundError:
            # A successful start may retire the file after the directory scan.
            continue
        records.append(record)
    return tuple(records)


def _read_stop_record(path: Path) -> StopRecord:
    payload = json.loads(path.read_bytes())
    items = tuple(AbandonedWork(item['kind'], item['form'], item['job_id'],
                                tuple(item['project_ids']), tuple(item['files']),
                                item['outcome']) for item in payload['abandoned'])
    return StopRecord(payload['runtime_instance_id'], payload['written_at'], items)


def _write_stop_record(path: Path, record: StopRecord) -> None:
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.stop-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(asdict(record), stream, ensure_ascii=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _stop_record_text(value: str) -> str:
    return value.replace('\r', r'\r').replace('\n', r'\n')


def _stop_record_header_fields(record: StopRecord) -> dict[str, str]:
    return {
        'runtime_instance_id': _stop_record_text(record.runtime_instance_id),
        'written_at': _stop_record_text(record.written_at),
    }


def _stop_record_item_fields(item: AbandonedWork) -> dict[str, str]:
    return {
        'kind': item.kind,
        'form': item.form,
        'job_id': _stop_record_text(item.job_id),
        'projects': _stop_record_text(', '.join(item.project_ids) or '-'),
        'files': _stop_record_text(', '.join(item.files) or '-'),
    }


def _stop_record_item_line(item: AbandonedWork, write_line):
    fields = _stop_record_item_fields(item)
    if item.outcome == 'not_committed':
        return write_line('store-stop-record-item-not-committed', **fields)
    if item.outcome == 'not_yet_known':
        return write_line('store-stop-record-item-not-yet-known', **fields)
    if item.outcome == 'read_left_running':
        return write_line('store-stop-record-item-read-left-running', **fields)
    raise ValueError('unknown stop record outcome')


def stop_record_lines(record: StopRecord) -> tuple[str, ...]:
    """Render one header and one line per item, preserving uncertain outcomes."""
    header = strings.render('store-stop-record-header', **_stop_record_header_fields(record))
    items = (_stop_record_item_line(item, strings.render) for item in record.abandoned)
    return (header, *items)


def emit_stop_record_lines(record: StopRecord) -> None:
    """Emit the same record lines, in order, flushing each to stderr."""
    strings.emit('stderr', 'store-stop-record-header', **_stop_record_header_fields(record))
    emit_line = partial(strings.emit, 'stderr')
    for item in record.abandoned:
        _stop_record_item_line(item, emit_line)


def _sender_in_transaction(conn: sqlite3.Connection) -> bool:
    return conn.in_transaction


def _transfer_commit_outcome(sender_open: bool | None, original: BaseException,
                             failure: BaseException | None) -> JobOutcome:
    if sender_open is True and failure is None:
        return JobOutcome(False, original, False, 'commit_failed')
    return JobOutcome(False, original, True, 'commit_unknown')


class WriterJob(Protocol):
    files: frozenset[str]
    def run(self, conn: sqlite3.Connection) -> JobOutcome: ...


class CalleeJob(Protocol):
    files: frozenset[str]
    def run(self, conn: sqlite3.Connection) -> JobOutcome: ...


@dataclass(frozen=True)
class DeclaredJob:
    declared: store_steps.Declared
    run: Callable[[Mapping[str, sqlite3.Connection]], JobOutcome]


T = TypeVar('T')
ProjectStopResult = Literal['stopped', 'already_stopped', 'not_recorded', 'not_known']
ProjectStartResult = Literal['started', 'started_not_served', 'not_stopped', 'still_stopped', 'not_known']

CREATE_WAIT_S = 30


@dataclass(frozen=True)
class CreateAnswer:
    project_id: str | None
    outcome: Literal['created', 'resumed', 'active'] | None
    answer: Literal['held', 'stopped', 'refused', 'served', 'not_served',
                    'project_held', 'indeterminate', 'timeout']


class _CreateReply:
    def __init__(self, deadline):
        self.deadline = deadline
        self.condition = threading.Condition()
        self.creation = None
        self.answer = None
        self.error = None

    def publish(self, *, creation=None, answer=None, error=None):
        with self.condition:
            if time.monotonic() >= self.deadline:
                return
            if creation is not None:
                self.creation = creation
            self.answer = answer
            self.error = error
            self.condition.notify()

    def wait(self):
        with self.condition:
            self.condition.wait_for(lambda: self.answer is not None or self.error is not None,
                                    max(0, self.deadline - time.monotonic()))
            if self.error is not None:
                raise self.error
            if self.answer is not None:
                return self.answer
            creation = self.creation
            return CreateAnswer(creation.project_id if creation else None,
                                creation.outcome if creation else None, 'timeout')


@dataclass(frozen=True)
class _CreateProject:
    name: str
    now_ms: int
    reply: _CreateReply


@dataclass(frozen=True)
class TransferJob:
    sender: str
    run: Callable[['TransferTurn'], JobOutcome]


class TurnClosed(Exception):
    """The connection or cursor outlived its turn."""


@dataclass(frozen=True)
class ReceiverUnavailable:
    project_id: str
    reason: Literal['project_not_served', 'layout_fault', 'rollback_failed', 'read_error',
                    'held', 'ledger_unproved', 'stopped_read_changed', 'guard_catalogue_unavailable']


class ReceiverRequired(Exception):
    def __init__(self, project_id: str, reason: str):
        self.project_id = project_id
        self.reason = reason
        super().__init__(project_id, reason)


class ReceiverAfterWrite(Exception):
    """A receiver cannot be read after sender writes open."""


class TransferTransactionEnded(Exception):
    """The writer lost a transaction belonging to this turn."""


class TurnCursor:
    def __init__(self, cursor, owner):
        self._cursor = cursor
        self._owner = owner

    def fetchone(self):
        return self._check().fetchone()

    def fetchall(self):
        return self._check().fetchall()

    def fetchmany(self, size=None):
        cursor = self._check()
        return cursor.fetchmany() if size is None else cursor.fetchmany(size)

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._check())

    @property
    def rowcount(self):
        return self._check().rowcount

    @property
    def lastrowid(self):
        return self._check().lastrowid

    @property
    def description(self):
        return self._check().description

    def close(self):
        if self._cursor is not None:
            self._cursor.close()
            self._cursor = None
            self._owner._cursors.discard(self)

    def _check(self):
        if self._cursor is None:
            raise TurnClosed()
        self._owner._check()
        return self._cursor


class TurnConnection:
    def __init__(self, conn):
        self._conn = conn
        self._cursors = set()
        self._writer_authorizer = None
        self._guards = []

    @property
    def in_transaction(self) -> bool:
        return self._check().in_transaction

    @contextmanager
    def guard(self, authorizer, progress=None):
        conn = self._check()
        layer = (authorizer, progress)
        self._guards.append(layer)
        try:
            self._install_guard(conn)
            yield
        finally:
            # Turn cleanup may have invalidated an unclosed guard.
            if self._guards and self._guards[-1] is layer:
                self._guards.pop()
                self._install_guard(conn)

    def _set_writer_authorizer(self, authorizer):
        self._writer_authorizer = authorizer
        self._check().set_authorizer(authorizer)

    def _install_guard(self, conn):
        writer_authorizer = self._writer_authorizer
        authorizer, progress = self._guards[-1] if self._guards else (None, None)
        if authorizer is None:
            conn.set_authorizer(writer_authorizer)
        else:
            def combined(*args):
                decision = writer_authorizer(*args)
                if decision == sqlite3.SQLITE_DENY:
                    return decision
                # An Engine-layer refusal is local to the statement.
                return authorizer(*args)
            conn.set_authorizer(combined)
        conn.set_progress_handler(progress, 0 if progress is None else 1)

    def _clear_guards(self):
        if self._guards:
            self._guards.clear()
            self._install_guard(self._check())

    def execute(self, sql, parameters=()) -> TurnCursor:
        return self._wrap(self._check().execute(sql, parameters))

    def executemany(self, sql, seq) -> TurnCursor:
        return self._wrap(self._check().executemany(sql, seq))

    def _wrap(self, cursor):
        wrapped = TurnCursor(cursor, self)
        self._cursors.add(wrapped)
        return wrapped

    def _check(self):
        if self._conn is None:
            raise TurnClosed()
        return self._conn

    def _invalidate(self):
        try:
            self._clear_guards()
        finally:
            self._conn = None
            self._writer_authorizer = None
            for cursor in tuple(self._cursors):
                cursor.close()


class TransferTurn:
    def __init__(self, writer, request, conns):
        self._writer = writer
        self._request = request
        self._conns = conns
        self._guard_catalogues = {}
        self._catalogue = TurnConnection(conns['catalogue'])
        self._sender = TurnConnection(conns[request.project_id])
        self._writes_open = False
        self._closed = False
        self._reading = False
        self._receivers = set()
        self._refusals = []
        self._required = None

    @property
    def catalogue(self) -> TurnConnection:
        return self._catalogue

    @property
    def sender(self) -> TurnConnection:
        return self._sender

    def read_receiver(
        self, project_id: str, kind: Literal['required', 'optional'],
        fn: Callable[[TurnConnection], T], *, route: Literal['served', 'stopped'] = 'served',
    ) -> T | ReceiverUnavailable:
        self._check_open()
        if self._reading or project_id == self._request.project_id or project_id in self._receivers:
            raise UndeclaredFile()
        if self._writes_open:
            raise ReceiverAfterWrite()
        if any(not conn.in_transaction for conn in self._conns.values()):
            raise TransferTransactionEnded()
        if kind not in ('required', 'optional') or route not in ('served', 'stopped'):
            raise UndeclaredFile()
        if route == 'stopped' and kind != 'required':
            raise UndeclaredFile()
        self._receivers.add(project_id)
        result = self._writer._transfer_read_receiver(self, project_id, fn, route)
        if isinstance(result, ReceiverUnavailable) and kind == 'required':
            error = ReceiverRequired(result.project_id, result.reason)
            if self._required is None:
                self._required = error
            raise error
        return result

    def open_sender_writes(self) -> None:
        self._check_open()
        self._writer._transfer_open_sender(self)

    def _check_open(self):
        if self._closed:
            raise TurnClosed()


_TRANSFER_CONTROL = frozenset({
    sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_PRAGMA,
})
_TRANSFER_WRITES = frozenset({
    sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_TEMP_INDEX,
    sqlite3.SQLITE_CREATE_TEMP_TABLE, sqlite3.SQLITE_CREATE_TEMP_TRIGGER, sqlite3.SQLITE_CREATE_TEMP_VIEW,
    sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_VIEW, sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_DROP_TEMP_INDEX,
    sqlite3.SQLITE_DROP_TEMP_TABLE, sqlite3.SQLITE_DROP_TEMP_TRIGGER, sqlite3.SQLITE_DROP_TEMP_VIEW,
    sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_DROP_VIEW, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE,
    sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_REINDEX, sqlite3.SQLITE_ANALYZE,
    sqlite3.SQLITE_CREATE_VTABLE, sqlite3.SQLITE_DROP_VTABLE,
})


SEAL_DRAIN_S = 10


class StopDeadline:
    """Read-only stop budget for hooks, armed once by the writer."""

    def __init__(self):
        self._deadline: float | None = None

    def at(self) -> float | None:
        return self._deadline

    def _arm(self, deadline: float):
        if self._deadline is None:
            self._deadline = deadline


class WriterHooks(Protocol):
    def catalogue_opened(self) -> None: ...
    def ledger_opened(self, project_id: str) -> None: ...
    def ledger_serving(self, project_id: str) -> None: ...
    def ledger_closing(self, project_id: str, *, deadline: StopDeadline | None = None) -> bool: ...
    def catalogue_closing(self, *, deadline: StopDeadline | None = None) -> bool: ...


class StorePort(Protocol):
    def submit(self, project_id: str, job: WriterJob) -> JobOutcome: ...
    def submit_callee(self, project_id: str, job: CalleeJob) -> JobOutcome: ...
    def submit_hold_release(self, project_id: str, job: WriterJob) -> JobOutcome: ...
    def hold_release_file(self, project_id: str) -> str: ...
    def submit_declared(self, job: DeclaredJob) -> JobOutcome: ...
    def submit_transfer(self, job: TransferJob) -> JobOutcome: ...
    def read_declared(self, declared: store_steps.Declared,
                      fn: Callable[[Mapping[str, sqlite3.Connection]], T]) -> T: ...
    def read(self, project_id: str, fn: Callable[[sqlite3.Connection], T]) -> T: ...
    def read_catalogue(self, fn: Callable[[sqlite3.Connection], T]) -> T: ...
    def ledger_file(self, project_id: str) -> str: ...
    def store_id(self) -> str: ...
    def served_projects(self) -> frozenset[str]: ...
    def request_project_stop(self, project_id: str, principal: str) -> ProjectStopResult: ...
    def request_project_start(self, project_id: str, principal: str) -> ProjectStartResult: ...
    def request_project_create(self, name: str, now_ms: int) -> CreateAnswer: ...


@dataclass(frozen=True)
class StartResult:
    state: Literal['serving', 'held']
    causes: tuple[str, ...]
    port: StorePort


class _HeldPort:
    def __init__(self, writer):
        self._writer = writer

    def read_catalogue(self, fn):
        return self._writer.read_catalogue(fn)

    def store_id(self):
        return self._writer.store_id()

    def submit_declared(self, job):
        if job.declared.ledgers:
            raise WriterUnavailable('store_held')
        return self._writer.submit_declared(job)

    def read_declared(self, declared, fn):
        if declared.ledgers:
            raise WriterUnavailable('store_held')
        return self._writer.read_declared(declared, fn)

    def _refuse(self, *_args, **_kwargs):
        raise WriterUnavailable('store_held')

    submit = submit_callee = submit_transfer = read = ledger_file = served_projects = _refuse
    submit_hold_release = hold_release_file = _refuse
    request_project_stop = request_project_start = request_project_create = _refuse


class _FaultedPort:
    def __init__(self, cause, error):
        self._cause = cause
        self.error = error

    def _refuse(self, *_args, **_kwargs):
        raise WriterUnavailable(self._cause) from self.error

    submit = submit_callee = submit_declared = submit_transfer = _refuse
    read_declared = read = read_catalogue = ledger_file = store_id = served_projects = _refuse
    submit_hold_release = hold_release_file = _refuse
    request_project_stop = request_project_start = request_project_create = _refuse


_WRITER_ROLLBACK_PROOF = object()


def rolled_back(error: BaseException) -> bool:
    """Report this writer job's completed rollback on the current raise."""
    return getattr(error, '_writer_rollback_proof', None) is _WRITER_ROLLBACK_PROOF


def _clear_rollback_proof(error: BaseException) -> None:
    try:
        del error._writer_rollback_proof
    except AttributeError:
        pass


class CalleeLeftTransaction(Exception):
    """A callee returned without closing its transaction."""


class UndeclaredFile(ValueError):
    """A job declaration does not match its writer-owned files."""


class FileIdentityUnproved(UndeclaredFile):
    """A named file is missing or has a different identity."""


class _StoppedReceiverRestoreHeld(store_layout.LayoutFault):
    """A stopped ledger itself has an unreleased restore hold."""


class WriterUnavailable(Exception):
    """A stable reason for a writer refusal, without request material."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class NestedWriterJob(Exception):
    """The caller is already inside this writer and cannot wait on it."""


class TurnIndeterminate(Exception):
    """The caller must recover the result from durable state."""


@dataclass(frozen=True)
class _FileBinding:
    conn: sqlite3.Connection
    identity: tuple[int, int]


def _identity(path):
    stat = os.stat(path)
    return stat.st_dev, stat.st_ino


def _require_identity(path, expected):
    try:
        if _identity(path) == expected:
            return
    except FileNotFoundError:
        raise FileIdentityUnproved() from None
    except OSError:
        raise UndeclaredFile() from None
    raise FileIdentityUnproved()


@dataclass(frozen=True)
class Hold:
    kind: Literal['seal', 'other']
    cause: str


class ProjectHeld(Exception):
    def __init__(self, project_id: str, kind: Literal['seal', 'other'], cause: str):
        self.project_id, self.kind, self.cause = project_id, kind, cause
        super().__init__(cause)


@dataclass(frozen=True)
class JoinToken:
    project_id: str
    join_id: int
    binding_id: int | None
    stop_epoch: int
    hold_epoch: int


@dataclass(frozen=True)
class JoinOutcome:
    state: Literal['served', 'held', 'not_served', 'stopped', 'pending']
    kind: Literal['seal', 'other'] | None = None
    cause: str | None = None


# Twenty real macOS startup joins took 7.866 ms median and 10.656 ms max.
STARTUP_PROJECT_JOIN_WAIT_SECONDS = 1.0


class JoinTicket:
    def __init__(self, result: JoinOutcome | None = None):
        self._done = threading.Event()
        self._result = None
        self._startup_waiter = None
        self._refused_open = False
        if result is not None:
            self._resolve(result)

    def _resolve(self, result, *, refused_open=False):
        self._result = result
        self._refused_open = refused_open
        self._done.set()
        if self._startup_waiter is not None:
            self._startup_waiter.set()

    def _wake_startup_waiter(self, waiter: threading.Event) -> None:
        # The writer lock serializes attachment with resolution.
        if self._done.is_set():
            waiter.set()
        else:
            self._startup_waiter = waiter

    def wait(self, deadline: float) -> JoinOutcome:
        if self._done.wait(max(0, deadline - time.monotonic())):
            return self._result
        return JoinOutcome('pending')

    def _await_creation_join(self):
        self._done.wait()
        return self._result, self._refused_open


class JoinPort:
    def __init__(self, writer, token: JoinToken):
        self._writer = writer
        self._token = token

    def read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        return self._writer._join_port_call('join_read', self._token, fn=fn)

    def read_catalogue(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        return self._writer._join_port_call('join_read_catalogue', self._token, fn=fn)

    def submit(self, job: WriterJob) -> JobOutcome:
        return self._writer._join_port_call('join_submit', self._token, job=job)


@dataclass(frozen=True)
class _JoinEpochs:
    hold_epoch: int
    stop_epoch: int


@dataclass
class _JoinSlot:
    project_id: str
    ticket: JoinTicket
    state: Literal['queued', 'running', 'ending'] = 'queued'
    token: JoinToken | None = None
    binding: _FileBinding | None = None
    hook_opened: bool = False
    issued_epochs: _JoinEpochs | None = None
    clear_seq: int = 0
    rerun: bool = False
    successor: "_JoinSlot | None" = None


@dataclass
class GuardedCleanup:
    failure: BaseException | None = None
    _restore_hold: bool = False


@dataclass
class _Request:
    kind: str
    project_id: str | None = None
    job: WriterJob | CalleeJob | DeclaredJob | TransferJob | None = None
    bindings: dict[str, _FileBinding] = field(default_factory=dict)
    ready: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    result: object = None
    error: BaseException | None = None
    withdrawn: bool = False
    committing: bool = False
    read_fn: Callable[[Mapping[str, sqlite3.Connection]], object] | None = None
    read_route: Literal['served', 'stopped'] | None = None
    read_catalogue: bool = False
    transient: sqlite3.Connection | None = None
    receiver: sqlite3.Connection | None = None
    join_token: JoinToken | None = None
    join_slot: _JoinSlot | None = None
    join_error: BaseException | None = None
    join_serve: bool = False
    stop_id: str | None = None
    receiver_project: str | None = None
    created_turn: bool = False


def _unavailable(reason, cause):
    error = WriterUnavailable(reason)
    error.__cause__ = cause
    return error


class StoreWriter:
    def __init__(self, root: str | os.PathLike, *, runtime_instance_id: str,
                 phase_hook: Callable[[str], None] | None = None,
                 hooks: WriterHooks | None = None,
                 kind: Literal['production', 'isolated'] | None = None):
        self._root = root
        self._kind = kind
        self._runtime_instance_id = runtime_instance_id
        self._active_project = None
        self._phase_hook = phase_hook
        self._hooks = hooks
        self._stop_deadline = StopDeadline()
        self._queue = queue.Queue()
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._epoch = None
        self._holder = None
        self._store_guard = None
        self._store_arm = None
        self._project_members = {}
        self._stop_pending = None
        self._checkpoint_only = False
        self._checkpoint_reentry = False
        self._readers = {}
        self._reader_work: dict[object, AbandonedWork] = {}
        self._next_request_id = 0
        self._abandoned_job: AbandonedWork | None = None
        self._stop_report_lock = threading.Lock()
        self._stop_report: StopReport | None = None
        self._failed_closes = []
        self._requests = {}
        self._active_request = None
        self._close_complete = False
        self._local = threading.local()
        self._worker = None
        self._closed = False
        self._served = set()
        self._served_after_join = set()
        self._project_locks = {}
        self._project_admission = {}
        self._pending_project_start = set()
        self._closing_projects = set()
        self._pending_project_stop = set()
        self._rollback_errors = {}
        self._connections = {}
        self._ledger_files = {}
        self._conn = None
        self._catalogue = None
        self._catalogue_fault = None
        self._bindings: dict[str, _FileBinding] = {}
        self._started = threading.Event()
        self._start_error = None
        self._held_cause = None
        self._held_error = None
        self._startup_state = None
        self._start_result = None
        self._before_project_join = None
        self._start_hook = None
        self._settle_missed_attempt = None
        self._settle_missed_private = set()
        self._project_join = None
        self._joining = {}
        self._join_slot = {}
        self._startup_join_waits: dict[str, threading.Event] = {}
        self._startup_join_cancelled = False
        self._held = {}
        self._seal_clear_seq = {}
        self._release_intent = {}
        self._hold_epochs = {}
        self._stop_epochs = {}
        self._next_join_id = 0
        self._ledger_hook_handles = set()
        self._join_lanes = {}
        self._creation_lane = None

    @property
    def _join_thread(self):
        """Retain the first lane as the single-project custody observation."""
        with self._lock:
            first = next(iter(self._join_lanes.values()), None)
            return None if first is None else first[1]

    @property
    def runtime_instance_id(self) -> str:
        return self._runtime_instance_id

    def bind_service_owner(self, holder, epoch):
        self._holder = holder
        self._epoch = epoch

    def bind_store_arm(self, guard, arm, stopping, members):
        self._store_guard, self._store_arm, self._stop_pending = guard, arm, stopping
        self._admitted_members = members

    def _check_writer_admission(self, project_id=None):
        self._check_store_open()
        if project_id is None:
            self._store_guard._check_admitted_members(self._store_arm, self._admitted_members)
            if self._catalogue is not None:
                store_layout._require_admission_identity(self._catalogue, self._store_arm.store,
                                                         self._store_arm.project)
        elif self._store_guard.runtime_members(
                self._store_arm, project_id, phase='connected') != self._project_members[project_id]:
            raise store_layout.LayoutFault('member-changed')
        self._check_store_open()

    def _check_store_open(self):
        if self._store_guard is None:
            return
        self._store_guard._current(self._store_arm)
        if self._closed or self._stop_pending():
            if self._checkpoint_only:
                self._checkpoint_reentry = True
            raise WriterUnavailable('stopped')

    def verify_service_owner(self):
        if self._store_guard is not None:
            self._store_guard._current(self._store_arm)
        fd, path, identity = self._holder
        status = os.fstat(fd)
        if (status.st_dev, status.st_ino) != identity or status.st_nlink != 1:
            raise UndeclaredFile()
        _require_identity(path, identity)
        with self._lock:
            for label, binding in self._bindings.items():
                self._check_binding(label, binding)

    def _stop_attempt(self):
        return self._epoch.attempt if self._epoch is not None else None

    def _stop_interrupted(self, error, *, committing=False):
        """True for the stop's own interrupt, met before the commit is permitted."""
        return (not committing
                and isinstance(error, sqlite3.OperationalError)
                and getattr(error, 'sqlite_errorcode', 0) & 255 == sqlite3.SQLITE_INTERRUPT
                and self._stop_attempt() is not None)

    def _admission_closed(self):
        return self._epoch is not None and self._epoch.admission_closed

    def _service_stopping(self):
        return self._stop_pending is not None and self._stop_pending()

    def _require_running(self):
        if self._admission_closed() or self._service_stopping():
            raise WriterUnavailable('stopped')
        if self._closed or self._worker is None:
            if self._checkpoint_only:
                self._checkpoint_reentry = True
            raise WriterUnavailable('closed')

    def _require_project_startup(self):
        if self._startup_state in {'opening', 'hooking', 'held'}:
            raise WriterUnavailable('store_held')

    def _require_served(self, project_id):
        self._require_running()
        self._require_project_startup()
        if project_id not in self._served or not self._project_available(project_id):
            raise WriterUnavailable('project_not_served')

    def _check_files(self, project_id, job):
        self._check_job_file(self._ledger_files[project_id], job)

    @staticmethod
    def _check_job_file(path, job):
        files = getattr(job, 'files', None)
        if not isinstance(files, frozenset) or len(files) != 1:
            raise UndeclaredFile()
        try:
            actual = os.stat(next(iter(files)))
            expected = os.stat(path)
        except (OSError, TypeError, ValueError):
            raise UndeclaredFile() from None
        if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
            raise UndeclaredFile()

    def prepare_startup_join(self, projects: tuple[str, ...]) -> None:
        if not isinstance(projects, tuple) or any(not isinstance(project, str) for project in projects):
            raise TypeError('startup projects must be a tuple of project ids')
        # Publish the wait set at once, before the endpoint becomes visible.
        self._startup_join_waits = {project: threading.Event() for project in projects}
        if self._startup_join_cancelled:
            for wake in self._startup_join_waits.values():
                wake.set()

    def start_published_join(self, project_id: str) -> JoinTicket:
        with self._lock:
            wake = self._startup_join_waits[project_id]
            ticket = self.join_project(project_id)
            ticket._wake_startup_waiter(wake)
            return ticket

    def cancel_startup_join_wait(self) -> None:
        self._startup_join_cancelled = True
        for wake in self._startup_join_waits.values():
            wake.set()

    def _await_startup_join(self, project_id):
        wake = self._startup_join_waits.get(project_id)
        if (wake is None or getattr(self._local, 'join_lane', False)
                or threading.current_thread() in (self._worker, self._start_hook)):
            return
        # Never hold the writer lock or enqueue a project request while waiting.
        if not wake.is_set():
            wake.wait(STARTUP_PROJECT_JOIN_WAIT_SECONDS)
        # Even at the cap, normal admission owns the current served-state decision.
        if (self._startup_join_cancelled or self._admission_closed()
                or self._service_stopping()):
            raise WriterUnavailable('stopped')

    def ledger_file(self, project_id: str) -> str:
        if not self._nested():
            self._await_startup_join(project_id)
        with self._lock:
            self._require_served(project_id)
            return self._ledger_files[project_id]

    def served_projects(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._served)

    def store_id(self) -> str:
        def identity(conn):
            with closing(conn.execute('SELECT store_id FROM catalogue_identity WHERE id=1')) as cursor:
                return cursor.fetchone()[0]

        return self.read_catalogue(identity)

    @contextmanager
    def _reader(self, open_connection, check, label):
        reader = object()
        with self._changed:
            check()
            self._readers[reader] = None
        conn = None
        try:
            try:
                self._check_store_open()
                conn = open_connection()
            except store_layout.LayoutFault as error:
                if error.cause == 'no-writer' and self._stop_attempt() is not None:
                    raise WriterUnavailable('stopped') from error
                raise
            with self._changed:
                self._readers[reader] = conn
                self._reader_work[reader] = AbandonedWork(
                    'read', 'read', self._allocate_request_id('read'),
                    () if label == 'catalogue' else (label,),
                    (str(self._file_path(label)),), 'read_left_running')
                check()
            try:
                yield conn
            except sqlite3.OperationalError as error:
                if self._stop_interrupted(error):
                    raise WriterUnavailable('stopped') from error
                raise
        finally:
            try:
                if conn is not None:
                    self._close_handle(conn)
            finally:
                with self._changed:
                    del self._readers[reader]
                    self._reader_work.pop(reader, None)
                    self._changed.notify_all()

    def read(self, project_id: str, fn: Callable[[sqlite3.Connection], T]) -> T:
        if not self._nested():
            self._await_startup_join(project_id)
        if self._epoch is None and self._store_guard is None:
            with self._lock:
                self._require_served(project_id)
            conn = store_layout.open_ledger_readonly(self._root, project_id)
            try:
                return fn(conn)
            finally:
                conn.close()
        with self._lock:
            self._require_served(project_id)
            binding = self._bindings[project_id]

        def check():
            self._require_served(project_id)
            self._check_binding(project_id, binding)

        def open_connection():
            if self._store_guard is not None:
                with self._lock:
                    check()
                    self._check_writer_admission(project_id)
            return store_layout.open_ledger_readonly(self._root, project_id)

        with self._reader(open_connection, check, project_id) as conn:
            was_reading = getattr(self._local, 'reader', False)
            self._local.reader = True
            try:
                return fn(conn)
            finally:
                self._local.reader = was_reading

    def _file_path(self, label):
        if label == 'catalogue':
            return store_layout.catalogue_path(self._root)
        return store_layout.ledger_path(self._root, label)

    def _check_binding(self, label, binding):
        conn = self._catalogue if label == 'catalogue' else self._connections.get(label)
        if self._bindings.get(label) is not binding or conn is not binding.conn:
            raise UndeclaredFile()
        _require_identity(self._file_path(label), binding.identity)

    def _require_catalogue(self):
        self._require_running()
        if self._catalogue_fault is not None:
            raise _unavailable('catalogue_faulted', self._catalogue_fault)
        if self._startup_state == 'opening' and not self._started.is_set():
            raise WriterUnavailable('store_held')
        return self._bindings['catalogue']

    def read_catalogue(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        if self._nested():
            raise NestedWriterJob()
        with self._lock:
            binding = self._require_catalogue()
            self._check_binding('catalogue', binding)
        def open_connection():
            try:
                return store_layout.open_catalogue_readonly(self._root)
            except store_layout.LayoutFault as error:
                if error.cause == 'no-writer':
                    raise _unavailable('store_held', error) from error
                raise

        def check():
            self._require_catalogue()
            self._check_binding('catalogue', binding)

        with self._reader(open_connection, check, 'catalogue') as conn:
            self._local.active = True
            try:
                return fn(conn)
            finally:
                self._local.active = False

    def _admit_declared(self, job, *, created_turn=False):
        ledgers = dict(job.declared.ledgers)
        if created_turn:
            if job.declared.catalogue != 'read' or list(ledgers.values()) != ['created']:
                raise UndeclaredFile()
            try:
                _, project = store_layout.declared_order(True, ledgers)
            except (TypeError, ValueError) as error:
                raise UndeclaredFile() from error
            self._require_created_candidate(project)
            binding = self._require_catalogue()
            self._check_binding('catalogue', binding)
            return {'catalogue': binding}
        if (job.declared.catalogue != 'written' or len(ledgers) > 1
                or any(mode != 'read' for mode in ledgers.values())):
            raise UndeclaredFile()
        try:
            labels = store_layout.declared_order(True, ledgers)
        except (TypeError, ValueError) as error:
            raise UndeclaredFile() from error
        bindings = {'catalogue': self._require_catalogue()}
        for project in labels[1:]:
            self._require_served(project)
            bindings[project] = self._bindings[project]
        for label, binding in bindings.items():
            self._check_binding(label, binding)
        return bindings

    def _require_created_candidate(self, project):
        if (project in self._served or project in self._connections or project in self._join_slot
                or project in self._joining or project in self._held
                or project in self._rollback_errors or project in self._pending_project_stop
                or project in self._pending_project_start or not self._project_available(project)):
            raise UndeclaredFile()

    def start(self, *, mode: Literal['service'] | None = None,
              before_joins: Callable[[StorePort], None] | None = None,
              before_project_join: Callable[[StorePort], None] | None = None,
              project_join: Callable[[JoinPort, str], None] | None = None) -> None:
        if mode not in (None, 'service'):
            raise ValueError('unsupported startup mode')
        if mode is None and any(hook is not None for hook in (before_joins, before_project_join, project_join)):
            raise ValueError('start hooks require service mode')
        with self._lock:
            if self._worker is not None and (mode == 'service' or self._startup_state is not None):
                raise RuntimeError('writer already started')
            if self._admission_closed():
                raise WriterUnavailable('stopped')
            if self._closed:
                raise WriterUnavailable('closed')
            if self._worker is None:
                if mode == 'service':
                    self._startup_state = 'opening'
                    self._before_project_join = before_project_join
                    self._project_join = project_join
                self._worker = threading.Thread(target=self._work, name='store-writer')
                self._worker.start()
                if mode == 'service':
                    self._start_hook = threading.Thread(target=self._run_start_hook,
                                                        args=(before_joins,),
                                                        name='store-writer-start-hook')
                    try:
                        self._start_hook.start()
                    except BaseException:
                        self._start_hook = None
                        raise
                    return
        self._started.wait()
        if self._start_error is not None:
            with self._lock:
                self._closed = True
            self._worker.join()
            raise self._start_error

    def _run_start_hook(self, before_joins):
        self._started.wait()
        with self._changed:
            if self._closed or self._admission_closed() or self._start_error is not None:
                return
            if self._held_cause is not None:
                result = StartResult('held', (self._held_cause,),
                                     _FaultedPort(self._held_cause, self._held_error))
                self._startup_state = result.state
                self._start_result = result
                self._changed.notify_all()
                return
            self._startup_state = 'hooking'
        try:
            if before_joins is not None:
                before_joins(self)
        except BaseException:
            result = StartResult('held', ('ingest_fault',), _HeldPort(self))
        else:
            result = StartResult('serving', (), self)
            self._retire_stop_records()
        with self._changed:
            if self._closed or self._admission_closed():
                return
            self._startup_state = result.state
            self._start_result = result
            self._changed.notify_all()

    def _wait_start_result(self, since):
        with self._changed:
            while True:
                if self._closed or self._admission_closed() or self._startup_state is None:
                    raise WriterUnavailable('closed')
                if self._start_error is not None:
                    raise self._start_error
                result = self._start_result
                if result is not None and (since is None
                                           or (result.state, result.causes) != (since.state, since.causes)):
                    return result
                self._changed.wait()

    def wait_started(self) -> StartResult:
        return self._wait_start_result(None)

    def wait_state_change(self, since: StartResult) -> StartResult:
        return self._wait_start_result(since)

    def _nested(self):
        return (threading.current_thread() is self._worker
                or getattr(self._local, 'active', False))

    def _phase(self, phase):
        if self._phase_hook is not None:
            self._phase_hook(phase)

    def _allocate_request_id(self, kind):
        self._next_request_id += 1
        return f'{kind}-{self._next_request_id}'

    def _call(self, request):
        if self._nested():
            raise NestedWriterJob()
        if request.join_token is None:
            if request.kind in {'job', 'callee', 'transfer', 'read'}:
                self._await_startup_join(request.project_id)
            elif request.kind == 'declared' and len(request.job.declared.ledgers) == 1:
                project_id, mode = next(iter(request.job.declared.ledgers.items()))
                if request.job.declared.catalogue == 'written' and mode == 'read':
                    self._await_startup_join(project_id)
        self._local.active = True
        try:
            job_id = getattr(request.job, 'job_id', None)
            with self._lock:
                if request.join_token is None:
                    self._require_running()
                if request.join_token is not None:
                    if not self._join_authorized(request.join_token):
                        raise WriterUnavailable('project_not_served')
                    if request.kind == 'join_submit':
                        self._check_files(request.project_id, request.job)
                elif request.kind in {'job', 'callee'}:
                    self._require_served(request.project_id)
                    self._check_files(request.project_id, request.job)
                elif request.kind == 'hold_release':
                    self._require_hold_release(request.project_id)
                    self._check_job_file(self._file_path(request.project_id), request.job)
                elif request.kind == 'open':
                    self._require_project_startup()
                elif request.kind == 'declared':
                    if request.job.declared.ledgers:
                        self._require_project_startup()
                    request.bindings = self._admit_declared(
                        request.job, created_turn=request.created_turn)
                    if request.created_turn:
                        request.project_id = next(iter(request.job.declared.ledgers))
                elif request.kind == 'transfer':
                    project = request.project_id
                    self._require_served(project)
                    labels = store_layout.declared_order(True, [project])
                    request.bindings = {labels[0]: self._require_catalogue(), labels[1]: self._bindings[project]}
                    self._require_declared_bindings(request.bindings)
                elif request.kind == 'read':
                    project = request.project_id
                    request.read_route = self._declared_read_route(project)
                    if project is not None:
                        self._require_project_startup()
                    if request.read_catalogue:
                        request.bindings['catalogue'] = self._require_catalogue()
                    if project is not None and request.read_route == 'served':
                        request.bindings[project] = self._bindings[project]
                    self._require_declared_bindings(request.bindings)
                if request.join_token is None:
                    self._require_running()
                fallback_id = self._allocate_request_id(request.kind)
                request.stop_id = job_id if type(job_id) is str and job_id else fallback_id
                self._requests[id(request)] = request
                self._queue.put(request)
            try:
                if request.join_token is not None:
                    self._phase('join_port_queued')
                elif request.kind in {'job', 'callee', 'declared', 'read', 'transfer', 'hold_release'}:
                    self._phase('queued')
            except BaseException:
                request.withdrawn = True
                raise
            finally:
                request.ready.set()
            request.done.wait()
            if request.error is not None:
                error = request.error
                context, cause = error.__context__, error.__cause__
                suppress_context = error.__suppress_context__
                try:
                    raise error
                except BaseException:
                    # Raising here can attach the caller's active exception.
                    error.__context__, error.__cause__ = context, cause
                    error.__suppress_context__ = suppress_context
                    raise
            return request.result
        finally:
            self._local.active = False

    def _join_stopped(self):
        return (self._closed or self._admission_closed() or self._stop_deadline.at() is not None
                or self._service_stopping())

    def _join_outcome(self, token):
        if self._join_stopped() or self._stop_epochs.get(token.project_id, 0) != token.stop_epoch:
            return JoinOutcome('stopped')
        return JoinOutcome('not_served')

    def _join_authorized(self, token, *, private=False):
        project = token.project_id
        slot = self._join_slot.get(project)
        return (slot is not None and slot.state == 'running' and slot.token is token
                and (private or (self._joining.get(project) == token.join_id
                                 and id(self._bindings.get(project)) == token.binding_id))
                and self._project_available(project) and not self._join_stopped()
                and self._stop_epochs.get(project, 0) == token.stop_epoch
                and self._hold_epochs.get(project, 0) == token.hold_epoch)

    def join_project(self, project_id: str) -> JoinTicket:
        with self._changed:
            if self._join_stopped():
                return JoinTicket(JoinOutcome('stopped'))
            if self._startup_state != 'serving':
                return JoinTicket(JoinOutcome('not_served'))
            if project_id in self._served:
                return JoinTicket(JoinOutcome('served'))
            if project_id in self._held and project_id not in self._join_slot:
                hold = self._held[project_id]
                return JoinTicket(JoinOutcome('held', hold.kind, hold.cause))
            slot = self._join_slot.get(project_id)
            if slot is not None:
                return (slot.successor or slot).ticket
            return self._queue_join(_JoinSlot(project_id, JoinTicket()))

    def _queue_join(self, slot):
        project = slot.project_id
        self._join_slot[project] = slot
        lane = self._join_lanes.get(project)
        if lane is None:
            jobs = queue.Queue()
            jobs.put(slot)
            thread = threading.Thread(target=self._run_joins, args=(jobs,), name='store-writer-join')
            self._join_lanes[project] = (jobs, thread)
            thread.start()
        else:
            lane[0].put(slot)
        return slot.ticket

    def _join_epochs(self, project):
        return _JoinEpochs(self._hold_epochs.get(project, 0), self._stop_epochs.get(project, 0))

    def _invalid_successor(self, project, epochs):
        if self._join_stopped() or self._stop_epochs.get(project, 0) != epochs.stop_epoch:
            return JoinOutcome('stopped')
        if (self._startup_state != 'serving' or not self._project_available(project)
                or self._hold_epochs.get(project, 0) != epochs.hold_epoch):
            return JoinOutcome('not_served')
        return None

    def seal_cleared(self, project_id: str, cause: str) -> None:
        with self._lock:
            self._seal_clear_seq[project_id] = self._seal_clear_seq.get(project_id, 0) + 1
            if self._join_stopped() or self._startup_state != 'serving':
                diagnostic = 'admission_closed'
            else:
                slot = self._join_slot.get(project_id)
                hold = self._held.get(project_id)
                if slot is not None and slot.state == 'running':
                    slot.rerun = True
                    return
                if slot is not None and slot.successor is not None:
                    return
                if hold is not None and hold.kind == 'seal':
                    self._held.pop(project_id)
                    if slot is None:
                        self._queue_join(_JoinSlot(project_id, JoinTicket()))
                    elif slot.state == 'ending':
                        slot.successor = _JoinSlot(project_id, JoinTicket(),
                                                   issued_epochs=self._join_epochs(project_id))
                    return
                diagnostic = 'not_seal_held'
        self._report_hook('seal_cleared', project_id, diagnostic)

    def end_hold(self, project_id: str, *, rejoin: bool = False) -> Hold | None:
        with self._lock:
            previous = self._held.pop(project_id, None)
            self._hold_epochs[project_id] = self._hold_epochs.get(project_id, 0) + 1
            self._release_intent.pop(project_id, None)
            slot = self._join_slot.get(project_id)
            if slot is not None:
                if slot.successor is not None:
                    slot.successor.ticket._resolve(JoinOutcome('not_served'))
                    slot.successor = None
                if slot.state == 'queued':
                    del self._join_slot[project_id]
                    slot.ticket._resolve(JoinOutcome('not_served'))
                    slot = None
            self._withdraw_join_requests(project_id)
            if rejoin and not self._join_stopped():
                self._release_intent[project_id] = self._join_epochs(project_id)
                if slot is None:
                    self._promote_join(project_id, None, resolved=True)
            return previous

    def _promote_join(self, project, slot, *, resolved):
        if self._join_slot.get(project) is not slot or (slot is not None and slot.state != 'ending'):
            return
        if slot is not None:
            del self._join_slot[project]
        successor = slot.successor if slot is not None else None
        intent = self._release_intent.pop(project, None)
        if intent is not None:
            if successor is not None:
                successor.ticket._resolve(JoinOutcome('not_served'))
            successor = _JoinSlot(project, JoinTicket(), issued_epochs=intent)
        if successor is not None:
            refusal = self._invalid_successor(project, successor.issued_epochs)
            if refusal is not None or not resolved:
                successor.ticket._resolve(refusal or JoinOutcome('not_served', cause='rollback_failed'))
            else:
                self._queue_join(successor)

    def _withdraw_join_requests(self, project):
        for request in self._requests.values():
            if (request.join_token is None or request.project_id != project
                    or request is self._active_request or request.done.is_set()):
                continue
            request.withdrawn = True
            request.error = WriterUnavailable('project_not_served')
            request.done.set()
            request.ready.set()

    def _run_joins(self, jobs):
        self._local.join_lane = True
        while (slot := jobs.get()) is not None:
            self._run_join(slot)

    def _run_join(self, slot):
        project = slot.project_id
        try:
            with self._project_request_lock(project):
                def eligible(conn):
                    stops = store_layout.open_stops(conn)
                    store_stopped = any(row.scope == 'store' for row in stops)
                    project_stopped = any(row.scope == 'project' and row.project_id == project
                                          for row in stops)
                    try:
                        store_layout.route(conn, project_id=project)
                    except store_layout.RouteUnavailable:
                        return False, store_stopped, project_stopped
                    return True, store_stopped, project_stopped

                active, store_stopped, project_stopped = self.read_catalogue(eligible)
                with self._lock:
                    if self._join_slot.get(project) is not slot:
                        return
                    invalid = self._invalid_successor(project, slot.issued_epochs) if slot.issued_epochs else None
                    blocked = invalid is not None or not active or self._join_stopped() or not self._project_available(project)
                    if blocked or store_stopped or project_stopped:
                        if project_stopped and not (blocked or store_stopped):
                            # Match an in-run project stop without opening the ledger for writing.
                            self._project_admission[project] = 'stopping'
                        stopped = store_stopped or project_stopped
                        self._release_queued_join(slot, invalid or (JoinOutcome('stopped') if stopped else None))
                        return
                    if slot.issued_epochs is None:
                        self._hold_epochs[project] = self._hold_epochs.get(project, 0) + 1
                    epochs = self._join_epochs(project)
                    self._next_join_id += 1
                    slot.state = 'running'
                    slot.clear_seq = self._seal_clear_seq.get(project, 0)
                    slot.token = JoinToken(project, self._next_join_id, None,
                                           epochs.stop_epoch, epochs.hold_epoch)
        except BaseException:
            with self._lock:
                self._release_queued_join(slot)
            return
        try:
            self._phase('join_revalidated')
            self._join_control('join_open', slot)
            with self._lock:
                token = slot.token
                authorized = self._join_authorized(token)
            if not authorized:
                self._join_control('join_end', slot)
                return
            if self._project_join is not None:
                self._project_join(JoinPort(self, token), project)
        except BaseException as error:
            self._join_control('join_end', slot, error)
        else:
            self._join_control('join_end', slot, None, serve=True)
            self._retire_stop_records()

    def _release_queued_join(self, slot, outcome=None):
        if self._join_slot.get(slot.project_id) is slot and slot.state == 'queued':
            del self._join_slot[slot.project_id]
            slot.ticket._resolve(outcome or JoinOutcome('stopped' if self._join_stopped() else 'not_served'))

    def _join_control(self, kind, slot, error=None, *, serve=False):
        request = _Request(kind, slot.project_id, join_slot=slot, join_error=error,
                           join_serve=serve)
        with self._lock:
            if self._join_slot.get(slot.project_id) is not slot or self._closed:
                return
            request.ready.set()
            self._queue.put(request)
        request.done.wait()
        if request.error is not None:
            raise request.error

    def _join_port_call(self, kind, token, *, fn=None, job=None):
        return self._call(_Request(kind, token.project_id, job,
                                   read_fn=fn, join_token=token))

    def _open_join_handle(self, project, cleanup):
        path = self._file_path(project)
        self._check_store_open()
        members = None
        if self._store_guard is not None:
            conn, members = self._open_guarded(project, purpose='join', cleanup=cleanup)
            identity = members[-1]
        else:
            identity = _identity(path)
            conn = store_layout.open_ledger(self._root, project)
        try:
            conn.isolation_level = None
            _require_identity(path, identity)
            return _FileBinding(conn, identity), os.path.realpath(path), members
        except BaseException as error:
            self._close_guarded_open(project, conn, error, cleanup)
            raise

    def _join_open(self, slot):
        project = slot.project_id
        with self._lock:
            if self._join_slot.get(project) is not slot:
                return
            allowed = self._join_authorized(slot.token, private=True)
            rollback = project in self._rollback_errors
        if not allowed or rollback:
            self._finalize_join(slot, forced='rollback_failed' if rollback else None)
            return
        cleanup = GuardedCleanup()
        try:
            slot.binding, path, members = self._open_join_handle(project, cleanup)
        except BaseException as error:
            if cleanup.failure is not None or (isinstance(error, store_layout.LayoutFault)
                                               and error.cause == 'close-unresolved'):
                self._finalize_join(slot, forced='rollback_failed')
            else:
                if cleanup._restore_hold:
                    error = ProjectHeld(project, 'other', 'restore_held')
                self._finalize_join(slot, error)
            return
        if self._hooks is not None:
            try:
                self._hooks.ledger_opened(project)
            except BaseException:
                self._report_hook('ledger_opened', project, 'raised')
                self._finalize_join(slot, refused_open=True)
                return
            slot.hook_opened = True
        with self._lock:
            if self._join_authorized(slot.token, private=True):
                slot.token = replace(slot.token, binding_id=id(slot.binding))
                self._connections[project] = slot.binding.conn
                self._bindings[project] = slot.binding
                self._ledger_files[project] = path
                if members is not None:
                    self._project_members[project] = members
                self._joining[project] = slot.token.join_id
                if slot.hook_opened:
                    self._ledger_hook_handles.add(project)
                return
        self._finalize_join(slot)

    def _join_finish(self, slot, error, *, serve):
        project = slot.project_id
        refused_open = False
        with self._lock:
            can_serve = serve and self._join_authorized(slot.token)
        if can_serve and self._hooks is not None:
            try:
                self._hooks.ledger_serving(project)
            except BaseException:
                self._report_hook('ledger_serving', project, 'raised')
                can_serve = False
                refused_open = True
        with self._lock:
            if can_serve and self._join_authorized(slot.token):
                self._joining.pop(project)
                self._served.add(project)
                self._served_after_join.add(project)
                del self._join_slot[project]
                slot.ticket._resolve(JoinOutcome('served'))
                return
        self._finalize_join(slot, error, refused_open=refused_open)

    def _finalize_join(self, slot, error=None, *, forced=None, refused_open=False):
        project = slot.project_id
        binding = slot.binding
        with self._lock:
            if self._join_slot.get(project) is not slot or slot.state != 'running':
                return
            published = binding is not None and self._bindings.get(project) is binding
            authorized = self._join_authorized(slot.token, private=not published)
            if forced is not None:
                outcome = JoinOutcome('not_served', cause=forced)
            elif not authorized:
                outcome = self._join_outcome(slot.token)
            elif (isinstance(error, ProjectHeld) and error.project_id == project
                  and error.kind == 'seal'
                  and (slot.rerun or slot.clear_seq != self._seal_clear_seq.get(project, 0))):
                epochs = _JoinEpochs(slot.token.hold_epoch, slot.token.stop_epoch)
                slot.successor = _JoinSlot(project, slot.ticket, issued_epochs=epochs)
                outcome = None
            elif isinstance(error, ProjectHeld) and error.project_id == project:
                self._held[project] = Hold(error.kind, error.cause)
                self._release_intent.pop(project, None)
                outcome = JoinOutcome('held', error.kind, error.cause)
            else:
                outcome = JoinOutcome('not_served')
            self._joining.pop(project, None)
            slot.state = 'ending'
            if outcome is not None:
                slot.ticket._resolve(outcome, refused_open=(
                    forced is not None or (authorized and (refused_open or error is not None))))
            self._withdraw_join_requests(project)
            close_private_hook = slot.hook_opened and not published
            if published:
                self._bindings.pop(project)
                self._connections.pop(project)
                self._ledger_files.pop(project, None)
                self._project_members.pop(project, None)
        resolved = forced is None
        try:
            if binding is not None:
                self._close_ledger(project, binding.conn, opened=close_private_hook)
        except BaseException as failure:
            with self._lock:
                self._rollback_errors[project] = failure
            resolved = False
        finally:
            with self._lock:
                self._promote_join(project, slot, resolved=resolved)

    def _run_join_port(self, request):
        token = request.join_token
        project = token.project_id
        binding = self._bindings[project]
        if request.kind == 'join_submit':
            self._active_project, self._conn = project, binding.conn
            return self._run_job(request.job)
        if request.kind == 'join_read_catalogue':
            with self._lock:
                self._check_binding('catalogue', self._require_catalogue())
            conn = store_layout.open_catalogue_readonly(self._root)
            with self._lock:
                request.transient = conn
            try:
                return self._join_read(request.read_fn, conn), None
            finally:
                self._close_handle(conn)

        def read_only(conn):
            conn.execute('PRAGMA query_only=ON').close()
            try:
                return request.read_fn(conn)
            finally:
                conn.execute('PRAGMA query_only=OFF').close()

        return self._join_read(read_only, binding.conn), None

    def _join_read(self, read_fn, conn):
        try:
            return read_fn(conn)
        except sqlite3.OperationalError as error:
            if self._stop_interrupted(error):
                raise WriterUnavailable('stopped') from error
            raise

    def _close_ledger(self, project, conn, *, opened=False):
        with self._lock:
            if project in self._ledger_hook_handles:
                self._ledger_hook_handles.remove(project)
                opened = True
        try:
            if opened:
                try:
                    self._hooks.ledger_closing(project, deadline=self._stop_deadline)
                except BaseException:
                    self._report_hook('ledger_closing', project, 'raised')
        finally:
            self._close_handle(conn)

    def open_project(self, project_id: str) -> None:
        self._call(_Request('open', project_id))

    def submit(self, project_id: str, job: WriterJob) -> JobOutcome:
        return self._call(_Request('job', project_id, job))

    def submit_callee(self, project_id: str, job: CalleeJob) -> JobOutcome:
        return self._call(_Request('callee', project_id, job))

    def _require_hold_release(self, project_id):
        self._require_running()
        self._require_project_startup()
        if self._join_stopped():
            raise WriterUnavailable('stopped')
        if (self._store_guard is None or project_id in self._connections
                or not self._project_available(project_id)
                or self._held.get(project_id) != Hold('other', 'restore_held')):
            raise WriterUnavailable('project_not_restore_held')
        if project_id in self._rollback_errors:
            raise _unavailable('rollback_failed', self._rollback_errors[project_id])

    def hold_release_file(self, project_id: str) -> str:
        """Declare the ledger for this one write path without making it served."""
        with self._lock:
            self._require_hold_release(project_id)
            return str(self._file_path(project_id))

    def submit_hold_release(self, project_id: str, job: WriterJob) -> JobOutcome:
        """Run one worker turn on an unserved restore-held ledger."""
        return self._call(_Request('hold_release', project_id, job))

    def submit_declared(self, job: DeclaredJob) -> JobOutcome:
        return self._call(_Request('declared', job=job))

    def _submit_created(self, job: DeclaredJob) -> JobOutcome:
        return self._call(_Request('declared', job=job, created_turn=True))

    def request_project_create(self, name: str, now_ms: int) -> CreateAnswer:
        if (self._nested() or getattr(self._local, 'reader', False)
                or getattr(self._local, 'join_lane', False)
                or getattr(self._local, 'creation_lane', False)):
            raise NestedWriterJob()
        with self._lock:
            self._require_running()
            self._require_project_startup()
            self._require_catalogue()
            reply = _CreateReply(time.monotonic() + CREATE_WAIT_S)
            if self._creation_lane is None:
                jobs = queue.Queue()
                worker = threading.Thread(target=self._run_creations, args=(jobs,),
                                          name='store-creation', daemon=True)
                worker.start()
                self._creation_lane = jobs, worker
            jobs, _ = self._creation_lane
            jobs.put(_CreateProject(name, now_ms, reply))
        return reply.wait()

    def _run_creations(self, jobs):
        self._local.creation_lane = True
        while (request := jobs.get()) is not None:
            self._run_creation(request)

    def _run_creation(self, request):
        creation = None

        class CreatedLayoutRefusal(Exception):
            pass

        def answer(state):
            request.reply.publish(answer=CreateAnswer(
                creation.project_id if creation else None,
                creation.outcome if creation else None, state))

        class Turns:
            def run(turns, declared, body, *, fence_project=None):
                nonlocal creation
                if fence_project is not None:
                    raise UndeclaredFile()
                if declared.catalogue == 'read' and not declared.ledgers:
                    return self.read_declared(declared, body)
                job = DeclaredJob(declared, lambda conns: JobOutcome(True, body(conns)))
                submit = self._submit_created if declared.ledgers else self.submit_declared
                try:
                    outcome = submit(job)
                except store_layout.LayoutFault as error:
                    if not declared.ledgers:
                        raise
                    raise CreatedLayoutRefusal(error.cause) from error
                if outcome.indeterminate:
                    raise TurnIndeterminate()
                if not outcome.commit:
                    if outcome.fault == 'stop_unwritten':
                        raise WriterUnavailable('stopped')
                    raise RuntimeError('creation turn did not commit')
                if outcome.fault is not None:
                    raise WriterUnavailable(outcome.fault)
                if isinstance(outcome.value, store_create.Creation):
                    creation = outcome.value
                return outcome.value

        try:
            with self._lock:
                if self._join_stopped():
                    answer('stopped')
                    return
            creation = store_create.create_project(Turns(), request.name, now_ms=request.now_ms)
        except store_create.CreationHeld:
            request.reply.publish(answer=CreateAnswer(None, None, 'project_held'))
        except CreatedLayoutRefusal as error:
            answer({'creation-held': 'held', 'creation-stopped': 'stopped'}.get(
                error.args[0], 'refused'))
        except WriterUnavailable as error:
            if error.reason in ('closed', 'stopped'):
                answer('stopped')
            else:
                request.reply.publish(error=error)
        except TurnIndeterminate:
            answer('indeterminate')
        except BaseException as error:
            request.reply.publish(error=error)
        else:
            request.reply.publish(creation=creation)
            try:
                project = creation.project_id
                ticket = self.join_project(project)
                joined, refused_open = ticket._await_creation_join()
                with self._lock:
                    served = (self._startup_state == 'serving' and not self._join_stopped()
                              and project in self._served and self._project_available(project))
                if joined.state in ('held', 'stopped'):
                    answer(joined.state)
                elif refused_open:
                    answer('refused')
                else:
                    answer('served' if served else 'not_served')
            except BaseException as error:
                request.reply.publish(error=error)

    def submit_transfer(self, job: TransferJob) -> JobOutcome:
        return self._call(_Request('transfer', job.sender, job))

    def read_declared(self, declared: store_steps.Declared,
                      fn: Callable[[Mapping[str, sqlite3.Connection]], T]) -> T:
        try:
            ledgers = dict(declared.ledgers)
            if (declared.catalogue not in (None, 'read') or len(ledgers) > 1
                    or any(mode != 'read' for mode in ledgers.values())):
                raise UndeclaredFile()
            projects = store_layout.declared_order(False, ledgers)
        except (TypeError, ValueError) as error:
            if isinstance(error, UndeclaredFile):
                raise
            raise UndeclaredFile() from error
        project = projects[0] if projects else None
        return self._call(_Request('read', project, read_fn=fn,
                                   read_catalogue=declared.catalogue == 'read'))

    def _declared_read_route(self, project):
        if project is None:
            return 'served'
        if project in self._rollback_errors:
            raise _unavailable('rollback_failed', self._rollback_errors[project])
        if project in self._served and self._project_available(project):
            return 'served'
        if (self._store_guard is not None and project not in self._served
                and self._project_admission.get(project) == 'stopping'
                and project not in self._pending_project_stop
                and project not in self._closing_projects):
            return 'stopped'
        raise WriterUnavailable('project_not_served')

    def _project_available(self, project):
        return (self._project_admission.get(project, 'open') == 'open'
                and project not in self._closing_projects)

    def _project_request_lock(self, project):
        if self._nested() or getattr(self._local, 'reader', False):
            raise NestedWriterJob()
        with self._lock:
            self._require_running()
            return self._project_locks.setdefault(project, threading.Lock())

    def _fence_project(self, project):
        self._withdraw_join_requests(project)
        for request in self._requests.values():
            if request is self._active_request or request.done.is_set():
                continue
            direct = request.kind in {'job', 'callee', 'open', 'read', 'transfer'} and request.project_id == project
            declared = request.kind == 'declared' and project in request.bindings
            if direct or declared:
                request.withdrawn = True
                request.error = WriterUnavailable('project_not_served')
                request.done.set()
                request.ready.set()

    def _post_project_request(self, kind, project):
        request = _Request(kind, project)
        request.ready.set()
        self._requests[id(request)] = request
        self._queue.put(request)

    def _post_project_stop(self, project):
        with self._lock:
            if (project in self._served and project not in self._pending_project_stop
                    and project not in self._closing_projects
                    and not self._closed and not self._admission_closed()):
                self._pending_project_stop.add(project)
                self._post_project_request('project_stop', project)

    def _record_project(self, record, project, principal):
        def run(conns):
            event = record(conns['catalogue'], 'project', project, by=principal)
            return JobOutcome(True, event)

        return self.submit_declared(DeclaredJob(store_steps.Declared('written', {}), run))

    def _project_stop_row(self, project):
        try:
            rows = self.read_catalogue(store_layout.open_stops)
        except Exception:
            return None
        return any(row.scope == 'project' and row.project_id == project for row in rows)

    def request_project_stop(self, project_id: str, principal: str) -> ProjectStopResult:
        with self._project_request_lock(project_id):
            with self._changed:
                self._stop_epochs[project_id] = self._stop_epochs.get(project_id, 0) + 1
                self._project_admission[project_id] = 'stopping'
                self._release_intent.pop(project_id, None)
                self._fence_project(project_id)
            try:
                outcome = self._record_project(store_layout.record_stop, project_id, principal)
            except sqlite3.IntegrityError as error:
                if (getattr(error, 'sqlite_errorcode', None) == sqlite3.SQLITE_CONSTRAINT_UNIQUE
                        and "index 'engine_stops_one_open'" in str(error)):
                    return 'already_stopped'
                outcome = JobOutcome(False, None)
            except Exception:
                outcome = JobOutcome(False, None)
            if outcome.commit:
                self._post_project_stop(project_id)
                return 'stopped'
            try:
                rows = self.read_catalogue(store_layout.open_stops)
            except Exception:
                return 'not_known'
            if any(row.scope == 'project' and row.project_id == project_id for row in rows):
                self._post_project_stop(project_id)
                return 'stopped' if outcome.indeterminate else 'already_stopped'
            if not any(row.scope == 'store' for row in rows):
                with self._lock:
                    self._project_admission[project_id] = (
                        'starting' if project_id in self._pending_project_start else 'open')
            return 'not_recorded'

    def request_project_start(self, project_id: str, principal: str) -> ProjectStartResult:
        with self._project_request_lock(project_id):
            with self._lock:
                was_pending = project_id in self._pending_project_start
                self._pending_project_start.add(project_id)
                if self._project_admission.get(project_id) != 'stopping':
                    self._project_admission[project_id] = 'starting'
            try:
                outcome = self._record_project(store_layout.record_start, project_id, principal)
            except Exception:
                outcome = JobOutcome(False, None)
            if outcome.commit:
                row = False
                if outcome.value is None and not was_pending:
                    with self._lock:
                        self._pending_project_start.discard(project_id)
                        self._project_admission[project_id] = 'open'
                    return 'not_stopped'
            else:
                row = self._project_stop_row(project_id)
            with self._lock:
                if row is None:
                    self._project_admission[project_id] = 'starting'
                    return 'not_known'
                if row:
                    if not was_pending:
                        self._pending_project_start.discard(project_id)
                    self._project_admission[project_id] = 'stopping'
                    return 'still_stopped'
                self._project_admission[project_id] = 'starting'
                if not self._can_publish_start():
                    return 'started_not_served'
            if self._before_project_join is not None:
                try:
                    self._before_project_join(self)
                except BaseException:
                    return 'started_not_served'
            with self._lock:
                if not self._can_publish_start():
                    return 'started_not_served'
                self._pending_project_start.discard(project_id)
                self._project_admission[project_id] = 'open'
                if self._hooks is None and self._project_join is None:
                    self._post_project_request('open', project_id)
                else:
                    self.join_project(project_id)
            return 'started'

    def _can_publish_start(self):
        return (not self._closed and not self._admission_closed()
                and self._startup_state in (None, 'serving'))

    def _project_stop(self, project):
        self._phase('project_stop')
        with self._changed:
            if self._project_admission.get(project) != 'stopping':
                return
            conn = self._connections.get(project)
            if conn is None:
                return
            self._closing_projects.add(project)
        try:
            self._close_ledger(project, conn)
        except BaseException as error:
            with self._changed:
                self._rollback_errors[project] = error
            raise
        with self._changed:
            self._served.discard(project)
            self._connections.pop(project, None)
            self._bindings.pop(project, None)
            self._ledger_files.pop(project, None)
            self._closing_projects.discard(project)

    def _request_close(self):
        if not self._closed:
            self._closed = True
            self._release_intent.clear()
            for slot in tuple(self._join_slot.values()):
                if slot.successor is not None:
                    slot.successor.ticket._resolve(JoinOutcome('stopped'))
                    slot.successor = None
                self._release_queued_join(slot)
            for jobs, _ in self._join_lanes.values():
                jobs.put(None)
            if self._creation_lane is not None:
                self._creation_lane[0].put(None)
            self._changed.notify_all()
            if self._worker is not None:
                request = _Request('close')
                request.ready.set()
                self._queue.put(request)

    def close(self) -> None:
        if (self._nested() or getattr(self._local, 'reader', False)
                or getattr(self._local, 'join_lane', False)
                or threading.current_thread() is self._start_hook):
            raise NestedWriterJob()
        with self._lock:
            self._request_close()
            worker = self._worker
        if worker is not None:
            worker.join()
        self._join_start_hook(None)
        self._join_lanes_settled(None)

    def _publish_stop_outcome(self, request):
        if request.done.is_set():
            return
        if request.kind in {'job', 'declared', 'callee', 'transfer', 'join_submit', 'hold_release'}:
            uncertain = request.committing or request.kind == 'callee'
            fault = 'stop_commit_unknown' if uncertain else 'stop_unwritten'
            request.result = JobOutcome(False, None, uncertain, fault)
            forms = {'job': 'worker', 'join_submit': 'worker', 'hold_release': 'worker',
                     'declared': 'declared', 'transfer': 'declared', 'callee': 'callee'}
            if self._abandoned_job is None and request.kind in forms:
                labels = set(request.bindings)
                if request.project_id is not None:
                    labels.add(request.project_id)
                if request.receiver_project is not None:
                    labels.add(request.receiver_project)
                self._abandoned_job = AbandonedWork(
                    'job', forms[request.kind], request.stop_id,
                    tuple(sorted(labels - {'catalogue'})),
                    tuple(str(self._file_path(label)) for label in sorted(labels)),
                    'not_yet_known' if uncertain else 'not_committed')
        else:
            request.error = WriterUnavailable('stopped')
        request.done.set()

    def fence_for_stop(self, attempt):
        with self._changed:
            self._stop_deadline._arm(attempt.active)
            active = self._active_request
            for request in self._requests.values():
                if request is not active:
                    request.withdrawn = True
                    request.error = WriterUnavailable('stopped')
                    request.done.set()
                    request.ready.set()
            self._request_close()
            connections = [conn for conn in self._readers.values() if conn is not None]
            if active is not None and active.kind in {'declared', 'read', 'transfer', 'join_read_catalogue', 'hold_release'}:
                connections.extend(binding.conn for binding in active.bindings.values())
                if active.transient is not None:
                    connections.append(active.transient)
                if active.receiver is not None:
                    connections.append(active.receiver)
            elif active is not None:
                conn = self._connections.get(active.project_id)
                if conn is not None:
                    connections.append(conn)

        interrupt = threading.Thread(target=self._interrupt, args=(connections,),
                                     name='store-stop-interrupt')
        interrupt.start()
        if active is not None:
            with self._changed:
                remaining = max(0, attempt.active - time.monotonic())
                if not self._changed.wait_for(lambda: self._active_request is not active, remaining):
                    self._publish_stop_outcome(active)
        interrupt.join(max(0, attempt.work - time.monotonic()))
        return not interrupt.is_alive()

    @staticmethod
    def _interrupt(connections):
        for conn in connections:
            try:
                conn.interrupt()
            except sqlite3.Error:
                # The original worker may have retired the handle.
                pass

    def _join_start_hook(self, deadline):
        with self._lock:
            hook = self._start_hook
        if hook is None:
            return True
        if hook is threading.current_thread():
            return False
        hook.join(None if deadline is None else max(0, deadline - time.monotonic()))
        return not hook.is_alive()

    def _join_lanes_settled(self, deadline):
        with self._lock:
            threads = tuple(thread for _, thread in self._join_lanes.values())
            if self._creation_lane is not None:
                threads += (self._creation_lane[1],)
        if threading.current_thread() in threads:
            return False
        for thread in threads:
            thread.join(None if deadline is None else max(0, deadline - time.monotonic()))
        return all(not thread.is_alive() for thread in threads)

    def settle_service_stop(self, attempt):
        with self._lock:
            if self._stop_attempt() is not attempt or self._settle_missed_attempt is attempt:
                return False
            worker = self._worker
        if worker is not None:
            worker.join(max(0, attempt.work - time.monotonic()))
        hook_ended = self._join_start_hook(attempt.work)
        join_ended = self._join_lanes_settled(attempt.work)
        with self._changed:
            worker_ended = worker is None or (not worker.is_alive()
                                             and (self._close_complete or self._start_error is not None))
            if not (worker_ended and hook_ended and join_ended):
                self._settle_missed_attempt = attempt
            settled = False
            if self._settle_missed_attempt is not attempt:
                self._changed.wait_for(lambda: not self._readers,
                                       max(0, attempt.work - time.monotonic()))
                settled = not self._readers and not self._failed_closes
        self.stop_report(attempt)
        return settled

    def stop_report(self, attempt) -> StopReport:
        """Build once from the cutoff publication and readers still open."""
        with self._stop_report_lock:
            if self._stop_attempt() is not attempt or attempt is None:
                return StopReport((), None, None, None)
            if self._stop_report is None:
                with self._lock:
                    job = () if self._abandoned_job is None else (self._abandoned_job,)
                    abandoned = job + tuple(self._reader_work.values())
                self._stop_report = self._finish_stop_report(attempt, abandoned)
            return self._stop_report

    def _finish_stop_report(self, attempt, abandoned):
        if not abandoned:
            return StopReport((), None, None, None)
        record = StopRecord(self._runtime_instance_id,
                            datetime.now(timezone.utc).isoformat(timespec='seconds'),
                            abandoned)
        filename = f'stop-{record.runtime_instance_id}.json'
        if Path(filename).name != filename:
            return StopReport(abandoned, record, None, 'invalid runtime instance id')
        path = Path(self._root) / 'writer' / filename
        error = []

        def write():
            try:
                _write_stop_record(path, record)
            except Exception as failure:
                error.append(str(failure))

        worker = threading.Thread(target=write, name='store-stop-record', daemon=True)
        worker.start()
        deadline = getattr(attempt, 'diagnostic', attempt.work)
        worker.join(max(0, deadline - time.monotonic()))
        if worker.is_alive():
            return StopReport(abandoned, record, None, 'timeout')
        if error:
            return StopReport(abandoned, record, None, error[0])
        return StopReport(abandoned, record, str(path), None)

    def _retire_stop_records(self):
        with self._lock:
            if self._startup_state is None or self._closed or self._admission_closed():
                return
            served = frozenset(self._served_after_join)
        for path in (Path(self._root) / 'writer').glob('stop-*.json'):
            if path.name == f'stop-{self._runtime_instance_id}.json':
                continue
            try:
                record = _read_stop_record(path)
                if path.name == f'stop-{record.runtime_instance_id}.json' and all(
                        served.issuperset(item.project_ids) for item in record.abandoned):
                    path.unlink(missing_ok=True)
            except (OSError, ValueError, TypeError, KeyError):
                # Leave unreadable, invalid or unremovable records for status.
                continue

    def settle_private_io(self, deadline, *, checkpoint=False):
        with self._changed:
            if checkpoint:
                self._checkpoint_only = True
            self._request_close()
            worker = self._worker
        if worker is not None:
            worker.join(None if deadline is None else max(0, deadline - time.monotonic()))
        hook_ended = self._join_start_hook(deadline)
        join_ended = self._join_lanes_settled(deadline)
        with self._changed:
            worker_ended = worker is None or (not worker.is_alive()
                                             and (self._close_complete or self._start_error is not None))
            if not (worker_ended and hook_ended and join_ended):
                self._settle_missed_private.add(deadline)
            if deadline in self._settle_missed_private:
                return False
            remaining = None if deadline is None else max(0, deadline - time.monotonic())
            return self._changed.wait_for(lambda: not self._readers, remaining) and not self._failed_closes

    def _close_handle(self, conn):
        try:
            conn.close()
        except BaseException:
            with self._lock:
                self._failed_closes.append(conn)
            raise

    @staticmethod
    def _report_hook(name, project, outcome):
        try:
            strings.report_diagnostic(RuntimeError(f'{name} {project or "none"} {outcome}'))
        except Exception:
            pass

    def _close_catalogue(self, conn):
        try:
            if self._hooks is not None:
                try:
                    self._hooks.catalogue_closing(deadline=self._stop_deadline)
                except BaseException:
                    self._report_hook('catalogue_closing', None, 'raised')
        finally:
            self._close_handle(conn)

    def _permit_commit(self):
        while True:
            with self._lock:
                stopped = self._admission_closed()
                attempt = self._stop_attempt()
                if not stopped or attempt is not None:
                    if attempt is not None and time.monotonic() >= attempt.active:
                        self._publish_stop_outcome(self._active_request)
                        return False
                    self._active_request.committing = True
                    break
            self._epoch.wait_for_attempt()
        if self._epoch is not None:
            self._phase('commit_permitted')
        return True

    def _guarded_failed_close(self, project_id, conn, failure):
        with self._lock:
            self._failed_closes.append(conn)
            self._rollback_errors[project_id] = failure

    def _close_guarded_open(self, project_id, conn, original, cleanup=None):
        try:
            conn.close()
        except BaseException as failure:
            if cleanup is not None:
                cleanup.failure = failure
            self._guarded_failed_close(project_id, conn, failure)
            original.add_note('cleanup close failed: ' + type(failure).__name__)

    def _open_guarded(self, project_id, *, purpose, guard_catalogue=None, cleanup=None,
                      restore_release=False):
        guard, arm = self._store_guard, self._store_arm
        self._check_store_open()
        members = guard.runtime_members(arm, project_id, phase='initial')

        catalogue = self._catalogue if guard_catalogue is None else guard_catalogue

        def require_admission():
            guard.runtime_admission(arm, project_id, catalogue, purpose=purpose)

        require_admission()

        def check():
            self._check_store_open()
            observed = guard.runtime_members(arm, project_id, phase='connected')
            if observed[:-1] != members[:-1]:
                raise store_layout.LayoutFault('member-changed')
            if observed[-1] != members[-1]:
                raise store_layout.ReceiverLedgerUnproved('member-changed')
            require_admission()

        def on_failed_close(conn, failure):
            if cleanup is not None:
                cleanup.failure = failure
            self._guarded_failed_close(project_id, conn, failure)

        conn = store_layout.open_ledger_runtime(self._root, project_id, check=check,
                                                on_failed_close=on_failed_close)
        try:
            restore_held = restore_cancel.held(conn, project_id) is not None
            if restore_release and not restore_held:
                raise WriterUnavailable('project_not_restore_held')
            if restore_held and not restore_release:
                if cleanup is not None:
                    cleanup._restore_hold = True
                if purpose == 'stopped_read':
                    raise _StoppedReceiverRestoreHeld('incumbent-hold')
                raise store_layout.LayoutFault('incumbent-hold')
            conn.isolation_level = None
            self._check_store_open()
        except BaseException as original:
            self._close_guarded_open(project_id, conn, original, cleanup)
            raise
        return conn, members

    def _open(self, project_id):
        with self._lock:
            if project_id in self._rollback_errors:
                raise _unavailable('rollback_failed', self._rollback_errors[project_id])
        guarded = self._store_guard is not None
        if not guarded and any(row.scope == 'store' or row.project_id == project_id
                               for row in store_layout.open_stops(self._catalogue)):
            with self._lock:
                self._project_admission[project_id] = 'stopping'
            return
        with self._lock:
            if not self._project_available(project_id):
                raise WriterUnavailable('project_not_served')
        if project_id not in self._connections:
            path = self._file_path(project_id)
            members = None
            self._check_store_open()
            if guarded:
                try:
                    conn, members = self._open_guarded(project_id, purpose='join')
                except store_layout.LayoutFault as failure:
                    if failure.cause == 'close-unresolved':
                        raise _unavailable('rollback_failed', failure) from failure
                    raise
                identity = members[-1]
            else:
                try:
                    identity = _identity(path)
                except FileNotFoundError:
                    raise store_layout.LayoutFault('missing') from None
                conn = store_layout.open_ledger(self._root, project_id)
            try:
                conn.isolation_level = None
                _require_identity(path, identity)
                path = os.path.realpath(path)
            except BaseException as original:
                if guarded:
                    self._close_guarded_open(project_id, conn, original)
                else:
                    self._close_handle(conn)
                raise
            with self._lock:
                if self._project_available(project_id):
                    self._connections[project_id] = conn
                    self._ledger_files[project_id] = path
                    self._bindings[project_id] = _FileBinding(conn, identity)
                    if members is not None:
                        self._project_members[project_id] = members
                    self._served.add(project_id)
                    return
            if guarded:
                refusal = WriterUnavailable('project_not_served')
                self._close_guarded_open(project_id, conn, refusal)
                raise refusal
            try:
                self._close_handle(conn)
            except BaseException as error:
                with self._lock:
                    self._rollback_errors[project_id] = error
                raise _unavailable('rollback_failed', error) from error
            raise WriterUnavailable('project_not_served')

    def _retire_failed_handle(self, failure):
        project = self._active_project
        with self._lock:
            conn = self._connections[project]
            self._conn = None
            self._rollback_errors[project] = failure
            slot = self._join_slot.get(project)
            joining = (slot is not None and slot.binding is not None
                       and slot.binding.conn is conn)
            if not joining:
                self._served.discard(project)
                self._bindings.pop(project, None)
                self._connections.pop(project)
        if joining:
            self._finalize_join(slot, forced='rollback_failed')
        else:
            self._close_ledger(project, conn)
        try:
            strings.emit('stderr', 'store-writer-rollback-failed')
        except Exception:
            pass
        try:
            strings.report_diagnostic(failure)
        except Exception:
            pass

    def _stop_rollback(self, rollback, interrupted):
        """Roll back after the stop's interrupt; return the failure for the caller, or None.

        Both rollbacks return the interrupt error itself even when ROLLBACK
        fails, so a failed ROLLBACK is read from the record it leaves, and
        answers as the permit-refused branch does.
        """
        project = self._active_project
        returned = rollback(interrupted)
        with self._lock:
            recorded = self._rollback_errors.get(project)
        if recorded is not None:
            return _unavailable('rollback_failed', recorded)
        return None if returned is interrupted else returned

    def _rollback(self, original=None, *, prove=False):
        failure = None
        try:
            self._conn.execute('ROLLBACK').close()
        except BaseException as error:
            failure = error
        if failure is not None:
            self._retire_failed_handle(failure)
            if original is not None:
                original.add_note('writer ROLLBACK failed: ' + type(failure).__name__
                                  + ' ' + str(getattr(failure, 'sqlite_errorname', None)))
                return original
            return _unavailable('rollback_failed', failure)
        if prove and original is not None:
            original._writer_rollback_proof = _WRITER_ROLLBACK_PROOF
        return original

    def _run_job(self, job, *, rollback=None, before_commit=None, commit=None, run=None):
        rollback = self._rollback if rollback is None else rollback

        def stop_unwritten(interrupted):
            # The path's own rollback gets the error, as on the raw path, so
            # hold-release settles its refused release.
            failure = None
            if self._conn is not None and self._conn.in_transaction:
                failure = self._stop_rollback(rollback, interrupted)
            return JobOutcome(False, None, False, 'stop_unwritten'), failure

        if self._active_project in self._rollback_errors:
            return None, _unavailable('rollback_failed', self._rollback_errors[self._active_project])
        self._phase('dequeued')
        try:
            self._conn.execute('BEGIN IMMEDIATE').close()
        except sqlite3.OperationalError as error:
            if getattr(error, 'sqlite_errorcode', 0) & 255 == sqlite3.SQLITE_BUSY:
                return None, _unavailable('busy', error)
            if self._stop_interrupted(error):
                return JobOutcome(False, None, False, 'stop_unwritten'), None
            return None, error
        original = None
        outcome = None
        try:
            self._phase('began')
            outcome = (job.run if run is None else run)(self._conn)
            self._phase('finishing')
        except BaseException as error:
            _clear_rollback_proof(error)
            original = error
        if not self._conn.in_transaction:
            value = original if original is not None else outcome.value
            return JobOutcome(False, value, True, 'job_ended_transaction'), None
        if self._stop_interrupted(original):
            return stop_unwritten(original)
        if original is not None:
            return None, rollback(original, prove=True)
        try:
            if outcome.commit:
                if before_commit is not None:
                    before_commit()
                if not self._permit_commit():
                    failure = rollback()
                    return JobOutcome(False, None, False, 'stop_unwritten'), failure
                if commit is None:
                    self._conn.execute('COMMIT').close()
                else:
                    try:
                        commit(self._conn)
                    except approvals.CommitRefused:
                        if self._active_request.kind == 'hold_release':
                            # Only the hold-release approvals callable promises
                            # this exception was raised before issuing COMMIT.
                            with self._lock:
                                self._active_request.committing = False
                        raise
            else:
                failure = rollback()
                if failure is not None:
                    return None, failure
        except BaseException as error:
            _clear_rollback_proof(error)
            original = error
        if self._stop_interrupted(original, committing=self._active_request.committing):
            return stop_unwritten(original)
        if original is not None:
            if self._conn is not None and self._conn.in_transaction:
                original = rollback(original)
            if self._epoch is not None and self._active_request.committing:
                return JobOutcome(False, original, True, 'commit_unknown'), None
            return None, original
        return outcome, None

    def _run_hold_release(self, request):
        project = request.project_id
        path = self._file_path(project)
        with self._lock:
            self._require_hold_release(project)
            self._check_job_file(path, request.job)
        conn, members = self._open_guarded(project, purpose='join', restore_release=True)
        with self._lock:
            request.transient = conn
        previous_project, previous_conn = self._active_project, self._conn
        self._active_project, self._conn = project, conn

        attempt = None

        def check_turn(*, released):
            with self._lock:
                self._require_hold_release(project)
                self._check_job_file(path, request.job)
            guard, arm = self._store_guard, self._store_arm
            if guard.runtime_members(arm, project, phase='connected') != members:
                raise store_layout.LayoutFault('member-changed')
            _require_identity(path, members[-1])
            guard.runtime_admission(arm, project, self._catalogue, purpose='join')
            has_hold = restore_cancel.held(conn, project) is not None
            if released and has_hold:
                raise WriterUnavailable('restore_hold_not_released')
            if not released and not has_hold:
                raise WriterUnavailable('project_not_restore_held')

        def before_release_commit():
            nonlocal attempt
            attempt = approvals.reserved_attempt(conn)
            check_turn(released=True)

        def settle_commit(ledger):
            approvals.commit(ledger)
            # The durable settlement did not cross the release's commit gate.
            with self._lock:
                request.committing = False

        def rollback(original=None, *, prove=False):
            reservation = attempt or approvals.reserved_attempt(conn)
            try:
                conn.execute('ROLLBACK').close()
            except BaseException as failure:
                with self._lock:
                    self._rollback_errors[project] = failure
                if original is not None:
                    original.add_note('hold-release rollback failed: ' + type(failure).__name__)
                    return original
                return failure
            if reservation is not None and isinstance(original, Exception):
                release_committing = request.committing
                try:
                    restore_cancel.settle_refused_release(
                        conn, project, reservation.ordinal, original, permit_commit=self._permit_commit)
                except approvals.OutcomeUnknown as unresolved:
                    return unresolved
                finally:
                    # The prompt void, even when committed, is not the release.
                    with self._lock:
                        request.committing = release_committing
            if prove and original is not None and reservation is None:
                original._writer_rollback_proof = _WRITER_ROLLBACK_PROOF
            return original

        result = error = None
        try:
            _require_identity(path, members[-1])
            settle = getattr(request.job, 'settle_prior', None)
            if settle is not None:
                result, error = self._run_job(
                    request.job, run=settle, rollback=rollback,
                    before_commit=lambda: check_turn(released=False), commit=settle_commit)
            if settle is None or (
                    error is None and result is not None and not result.indeterminate
                    and result.fault is None and (result.commit or result.value == 'nothing-open')):
                # Same worker request. No queued writer can interleave the passes.
                result = None
                try:
                    check_turn(released=False)
                except sqlite3.OperationalError as interrupted:
                    # The release's begin step: a settle pass before it stays committed.
                    if not self._stop_interrupted(interrupted):
                        raise
                    result = JobOutcome(False, None, False, 'stop_unwritten')
                else:
                    result, error = self._run_job(request.job, rollback=rollback,
                                                  before_commit=before_release_commit,
                                                  commit=approvals.commit)
        finally:
            self._active_project, self._conn = previous_project, previous_conn
            try:
                self._close_handle(conn)
            except BaseException as failure:
                with self._lock:
                    self._rollback_errors[project] = failure
                if result is not None and (result.commit or result.indeterminate):
                    result = JobOutcome(False, None, True, 'hold_release_close_failed')
                elif error is None:
                    raise
                else:
                    _clear_rollback_proof(error)
                    error.add_note('hold-release close failed: ' + type(failure).__name__)
            finally:
                with self._lock:
                    request.transient = None
        if result is not None and result.indeterminate:
            with self._lock:
                self._rollback_errors.setdefault(project, RuntimeError(result.fault))
        if result is not None and result.commit and error is None:
            with self._lock:
                if self._held.get(project) == Hold('other', 'restore_held'):
                    self.end_hold(project, rejoin=True)
        return result, error

    def _run_callee(self, job):
        if self._active_project in self._rollback_errors:
            return None, _unavailable('rollback_failed', self._rollback_errors[self._active_project])
        self._phase('dequeued')
        if self._conn.in_transaction:
            return None, self._rollback(CalleeLeftTransaction())
        original = None
        outcome = None
        try:
            self._phase('handed')
            outcome = job.run(self._conn)
            self._phase('returned')
        except BaseException as error:
            original = error
        try:
            in_transaction = self._conn.in_transaction
        except sqlite3.ProgrammingError as closed:
            self._retire_failed_handle(closed)
            if original is not None:
                original.add_note('writer handle closed by the job')
                return None, original
            return None, _unavailable('rollback_failed', closed)
        if self._stop_interrupted(original):
            failure = self._stop_rollback(self._rollback, original) if in_transaction else None
            return JobOutcome(False, None, True, 'stop_commit_unknown'), failure
        if in_transaction:
            original = self._rollback(original if original is not None else CalleeLeftTransaction())
        if original is not None:
            return None, original
        return outcome, None

    def _require_declared_bindings(self, bindings):
        # A queued request can reach the worker after a prior turn fenced a file.
        if self._catalogue_fault is not None:
            raise _unavailable('catalogue_faulted', self._catalogue_fault)
        for label, binding in bindings.items():
            if label in self._rollback_errors:
                raise _unavailable('rollback_failed', self._rollback_errors[label])
            self._check_binding(label, binding)

    def _retire_declared_file(self, label, conn, failure):
        with self._lock:
            self._bindings.pop(label)
            if label == 'catalogue':
                self._catalogue = None
                self._catalogue_fault = failure
            else:
                self._served.discard(label)
                self._rollback_errors[label] = failure
                self._connections.pop(label)
        try:
            if label == 'catalogue':
                self._close_catalogue(conn)
            else:
                self._close_ledger(label, conn)
        except Exception as close_error:
            failure.add_note(f'{label}: connection close failed: {type(close_error).__name__}')

    def _finish_declared(self, conns, original, read_label=None, temporary=None):
        failures = dict(store_layout.rollback_declared(conns))
        if read_label is not None and read_label not in failures:
            try:
                conns[read_label].execute('PRAGMA query_only=OFF').close()
            except BaseException as error:
                failures[read_label] = error
        for label, failure in failures.items():
            if label == temporary:
                with self._lock:
                    self._rollback_errors[label] = failure
            else:
                self._retire_declared_file(label, conns[label], failure)
            if original is not None:
                original.add_note(
                    f'{label}: declared cleanup failed: {type(failure).__name__} '
                    f'{getattr(failure, "sqlite_errorname", None)}'
                )
        return next(iter(failures.values()), None)

    def _run_declared(self, request):
        self._phase('dequeued')
        bindings = request.bindings
        self._require_declared_bindings(bindings)
        if request.created_turn:
            return self._run_created_turn(request)
        return self._run_declared_turn(request)

    def _run_created_turn(self, request):
        project = request.project_id
        path = self._file_path(project)
        with self._lock:
            self._require_running()
            self._require_created_candidate(project)
        guard, arm = self._store_guard, self._store_arm
        if guard is None:
            reserved = store_layout._row(
                self._catalogue, 'SELECT state,held_by_job FROM project_routes WHERE project_id=?',
                (project,))
            if reserved != ('creating', None):
                raise UndeclaredFile()
            conn = store_layout.open_ledger(self._root, project, create=True)
            identity = None
        else:
            self._check_store_open()
            catalogue = self._catalogue
            failed_close = partial(self._guarded_failed_close, project)

            def check():
                self._check_store_open()
                guard._runtime_create_admission(arm, project, catalogue)
                if guard.runtime_members(arm, project, phase='initial') != members:
                    raise store_layout.LayoutFault('member-changed')

            try:
                members = guard.runtime_create(arm, project, catalogue, on_failed_close=failed_close)
                identity = members[-1]
                conn = store_layout.open_ledger_runtime(
                    self._root, project, check=check, _created=True, on_failed_close=failed_close)
            except store_layout.LayoutFault as error:
                if error.cause == 'catalogue-rollback-failed':
                    self._retire_declared_file('catalogue', catalogue, error)
                raise
        with self._lock:
            request.transient = conn
        original = None
        try:
            conn.isolation_level = None
            if identity is None:
                identity = _identity(path)
            with self._lock:
                self._require_running()

            def check_created():
                with self._lock:
                    self._require_created_candidate(project)
                if guard is not None and guard.runtime_members(
                        arm, project, phase='connected') != members:
                    raise store_layout.LayoutFault('member-changed')
                try:
                    _require_identity(path, identity)
                except UndeclaredFile as error:
                    raise store_layout.LayoutFault('member-changed') from error

            return self._run_declared_turn(request, created=conn, check_created=check_created)
        except BaseException as error:
            original = error
            raise
        finally:
            try:
                self._close_handle(conn)
            except BaseException as failure:
                with self._lock:
                    self._rollback_errors[project] = failure
                if original is None:
                    raise
                original.add_note('created ledger close failed: ' + type(failure).__name__)
            finally:
                with self._lock:
                    request.transient = None

    def _run_declared_turn(self, request, *, created=None, check_created=None):
        bindings = request.bindings
        conns = {label: binding.conn for label, binding in bindings.items()}
        temporary = request.project_id if created is not None else None
        if created is None:
            read_label = next((label for label in conns if label != 'catalogue'), None)
            written = 'catalogue'
        else:
            conns[temporary] = created
            read_label = 'catalogue'
            written = temporary

        def check():
            self._require_declared_bindings(bindings)
            if check_created is not None:
                check_created()

        def finish(error, read=None):
            return self._finish_declared(conns, error, read, temporary=temporary)

        if created is not None:
            check()
        try:
            store_layout.begin_declared(conns, root=self._root)
        except BaseException as error:
            failure = finish(error)
            for label, binding in bindings.items():
                _require_identity(self._file_path(label), binding.identity)
            if (isinstance(error, sqlite3.OperationalError)
                    and getattr(error, 'sqlite_errorcode', 0) & 255 == sqlite3.SQLITE_BUSY):
                raise _unavailable('busy', error) from error
            if self._stop_interrupted(error):
                # A failed cleanup fenced its file; the stop does not hide it.
                if failure is not None:
                    raise _unavailable('rollback_failed', failure) from failure
                return JobOutcome(False, None, False, 'stop_unwritten')
            raise

        original = None
        outcome = None
        try:
            if read_label is not None:
                conns[read_label].execute('PRAGMA query_only=ON').close()
            self._phase('began')
            check()
            outcome = request.job.run(MappingProxyType(conns))
            if not isinstance(outcome, JobOutcome):
                raise TypeError('declared job must return JobOutcome')
            self._phase('finishing')
        except BaseException as error:
            original = error

        try:
            ended_early = any(not conn.in_transaction for conn in conns.values())
        except sqlite3.ProgrammingError as error:
            # A callback also ends its transaction if it closes the handle.
            if original is None:
                original = error
            ended_early = True
        if ended_early:
            value = original if original is not None else outcome.value
            failure = finish(original, read_label)
            fault = 'job_ended_transaction' if failure is None else 'rollback_failed'
            return JobOutcome(False, value, True, fault)
        if self._stop_interrupted(original):
            # The turn rolls back below; finish reports a failed rollback.
            original, outcome = None, JobOutcome(False, None, False, 'stop_unwritten')

        committed = False
        if original is None and outcome.commit and not outcome.indeterminate:
            try:
                if created is not None:
                    check()
                if self._permit_commit():
                    conns[written].execute('COMMIT').close()
                    committed = True
                else:
                    outcome = JobOutcome(False, None, False, 'stop_unwritten')
            except BaseException as error:
                original = error

        failure = finish(original, read_label)
        if original is not None:
            if self._epoch is not None and request.committing:
                return JobOutcome(False, original, True, 'commit_unknown')
            raise original
        if failure is not None:
            if committed:
                return replace(outcome, fault='rollback_failed')
            raise _unavailable('rollback_failed', failure) from failure
        return outcome

    def _transfer_authorizer(self, turn, label):
        def authorize(action, arg1, arg2, database, trigger):
            if action in _TRANSFER_CONTROL or (
                    action in _TRANSFER_WRITES
                    and (label != turn._request.project_id or not turn._writes_open)):
                turn._refusals.append((label, action))
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        return authorize

    def _require_transfer_running(self):
        if self._stop_attempt() is not None:
            raise WriterUnavailable('stopped')
        self._require_running()

    def _transfer_open_sender(self, turn):
        with self._changed:
            self._require_transfer_running()
            if turn._writes_open or turn._reading:
                raise UndeclaredFile()
            label = turn._request.project_id
            conn = turn._conns[label]
            if not conn.in_transaction:
                raise TransferTransactionEnded()
            conn.set_authorizer(None)
            try:
                conn.execute('PRAGMA query_only=OFF').close()
                turn._writes_open = True
            finally:
                turn.sender._install_guard(conn)

    def _cleanup_transfer_connections(self, conns, proxy_error=None, *, reset=True):
        failures = {} if proxy_error is None else dict(proxy_error)
        for label, conn in conns.items():
            try:
                conn.set_authorizer(None)
            except BaseException as error:
                failures.setdefault(label, error)
        for label, failure in store_layout.rollback_declared(conns).items():
            failures.setdefault(label, failure)
        if reset:
            for label, conn in conns.items():
                if label not in failures:
                    try:
                        conn.execute('PRAGMA query_only=OFF').close()
                    except BaseException as error:
                        failures[label] = error
        return failures

    def _finish_transfer(self, turn, original, *, prove=False):
        failures = {}
        turn._closed = True
        for label, proxy in (('catalogue', turn.catalogue), (turn._request.project_id, turn.sender)):
            try:
                proxy._invalidate()
            except BaseException as error:
                failures[label] = error
        failures = self._cleanup_transfer_connections(turn._conns, failures)
        for label, error in failures.items():
            self._retire_declared_file(label, turn._conns[label], error)
            if original is not None:
                original.add_note(f'{label}: transfer cleanup failed: {type(error).__name__}')
        guards_closed = True
        for project, catalogue in turn._guard_catalogues.items():
            try:
                self._close_handle(catalogue)
            except BaseException as error:
                guards_closed = False
                with self._changed:
                    self._rollback_errors[project] = error
        turn._guard_catalogues.clear()
        if prove and original is not None and not failures and guards_closed:
            original._writer_rollback_proof = _WRITER_ROLLBACK_PROOF
        return next(iter(failures.values()), None)

    def _pin_transfer_catalogue(self, catalogue):
        # A deferred BEGIN alone does not fix the WAL snapshot.
        with closing(catalogue.execute('SELECT count(*) FROM sqlite_schema')) as cursor:
            cursor.fetchone()

    def _run_transfer(self, request):
        self._phase('dequeued')
        bindings = request.bindings
        self._require_declared_bindings(bindings)
        conns = {label: binding.conn for label, binding in bindings.items()}
        turn = TransferTurn(self, request, conns)
        sender = request.project_id
        try:
            conns['catalogue'].execute('BEGIN').close()
            self._pin_transfer_catalogue(conns['catalogue'])
            conns['catalogue'].execute('PRAGMA query_only=ON').close()
            conns[sender].execute('BEGIN IMMEDIATE').close()
            conns[sender].execute('PRAGMA query_only=ON').close()
            turn.catalogue._set_writer_authorizer(self._transfer_authorizer(turn, 'catalogue'))
            turn.sender._set_writer_authorizer(self._transfer_authorizer(turn, sender))
        except BaseException as error:
            _clear_rollback_proof(error)
            self._finish_transfer(turn, error)
            for label, binding in bindings.items():
                _require_identity(self._file_path(label), binding.identity)
            if (isinstance(error, sqlite3.OperationalError)
                    and getattr(error, 'sqlite_errorcode', 0) & 255 == sqlite3.SQLITE_BUSY):
                raise _unavailable('busy', error) from error
            if self._stop_interrupted(error):
                return JobOutcome(False, None, False, 'stop_unwritten')
            raise

        original = None
        job_raised = False
        outcome = None
        try:
            self._phase('began')
            self._require_declared_bindings(bindings)
            with self._changed:
                self._require_transfer_running()
            try:
                outcome = request.job.run(turn)
            except BaseException:
                job_raised = True
                raise
            turn.catalogue._clear_guards()
            turn.sender._clear_guards()
            if not isinstance(outcome, JobOutcome):
                raise TypeError('transfer job must return JobOutcome')
            self._phase('finishing')
        except BaseException as error:
            _clear_rollback_proof(error)
            original = error

        try:
            ended_early = any(not conn.in_transaction for conn in conns.values())
        except sqlite3.ProgrammingError as error:
            if original is None:
                original = error
            ended_early = True
        if ended_early:
            value = original if original is not None else outcome.value
            failure = self._finish_transfer(turn, original)
            return JobOutcome(False, value, True, 'rollback_failed' if failure else 'job_ended_transaction')

        sender_open = None
        committed = False
        if turn._refusals:
            outcome = JobOutcome(False, None, False, 'turn_violation')
            original = None
        elif turn._required is not None:
            outcome = JobOutcome(False, turn._required, False, 'receiver_required')
            original = None
        elif original is None and outcome.commit and not outcome.indeterminate:
            if not turn._writes_open:
                outcome = JobOutcome(False, outcome.value, False, 'sender_not_opened')
            else:
                try:
                    for conn in conns.values():
                        conn.set_authorizer(None)
                    if self._permit_commit():
                        if outcome.records is None:
                            _commit_sender(conns[sender])
                        else:
                            _commit_sender(conns[sender], transaction=outcome.records)
                        committed = True
                    else:
                        outcome = JobOutcome(False, None, False, 'stop_unwritten')
                except BaseException as error:
                    _clear_rollback_proof(error)
                    if request.committing:
                        try:
                            sender_open = _sender_in_transaction(conns[sender])
                        except Exception:
                            sender_open = None
                    original = error

        failure = self._finish_transfer(turn, original, prove=job_raised and not request.committing)
        if original is not None:
            if request.committing:
                return _transfer_commit_outcome(sender_open, original, failure)
            if self._stop_attempt() is not None:
                _clear_rollback_proof(original)
                return JobOutcome(False, None, False, 'stop_unwritten')
            if failure is None:
                raise original
        if failure is not None:
            if committed:
                return replace(outcome, fault='rollback_failed')
            raise _unavailable('rollback_failed', failure) from failure
        return outcome

    def _require_transfer_stopped_snapshot(self, catalogue, project):
        if store_layout.any_hold(catalogue) is not None:
            raise store_layout.LayoutFault('incumbent-hold')
        stops = store_layout.open_stops(catalogue)
        if any(stop.scope == 'store' for stop in stops):
            raise store_layout.LayoutFault('incumbent-hold')
        if not any(stop.scope == 'project' and stop.project_id == project for stop in stops):
            raise store_layout.StoppedReadChanged('member-unproved')

    def _transfer_receiver_route(self, project):
        # The caller holds the state lock. During a transition the caller
        # should retry, even if an earlier hold is still visible.
        try:
            return self._declared_read_route(project)
        except WriterUnavailable as error:
            if (error.reason == 'project_not_served' and project in self._held
                    and project not in self._join_slot and self._project_available(project)
                    and project not in self._pending_project_start
                    and project not in self._pending_project_stop):
                raise WriterUnavailable('held') from None
            raise

    def _transfer_read_receiver(self, turn, project, fn, route):
        request = turn._request
        conn = proxy = None
        transient = route == 'stopped'
        callback_returned = False
        turn._reading = True
        try:
            try:
                if transient:
                    with self._changed:
                        self._require_transfer_running()
                        if self._transfer_receiver_route(project) != route:
                            raise WriterUnavailable('project_not_served')
                    # G-GUARD owns its transaction and sees a later snapshot
                    # than the one pinned by this turn.
                    try:
                        catalogue = store_layout.open_catalogue_readonly(self._root)
                    except (OSError, sqlite3.Error, store_layout.LayoutFault) as error:
                        raise store_layout.GuardCatalogueUnavailable('member-unproved') from error
                    turn._guard_catalogues[project] = catalogue
                    conn, members = self._open_guarded(project, purpose='stopped_read',
                                                       guard_catalogue=catalogue)
                    self._require_transfer_stopped_snapshot(turn._conns['catalogue'], project)
                with self._changed:
                    self._require_transfer_running()
                    if self._transfer_receiver_route(project) != route:
                        raise WriterUnavailable('project_not_served')
                    if transient:
                        _require_identity(self._file_path(project), members[-1])
                        request.transient = conn
                    else:
                        binding = self._bindings[project]
                        self._check_binding(project, binding)
                        conn = request.receiver = binding.conn
                    request.receiver_project = project
            except _StoppedReceiverRestoreHeld:
                return ReceiverUnavailable(project, 'held')
            except (store_layout.ReceiverLedgerUnproved, FileIdentityUnproved):
                return ReceiverUnavailable(project, 'ledger_unproved')
            except store_layout.StoppedReadChanged:
                return ReceiverUnavailable(project, 'stopped_read_changed')
            except store_layout.GuardCatalogueUnavailable:
                return ReceiverUnavailable(project, 'guard_catalogue_unavailable')
            except store_layout.LayoutFault as error:
                reason = 'rollback_failed' if error.cause == 'close-unresolved' else 'layout_fault'
                return ReceiverUnavailable(project, reason)
            except UndeclaredFile:
                return ReceiverUnavailable(project, 'layout_fault')
            except WriterUnavailable as error:
                if error.reason not in ('project_not_served', 'rollback_failed', 'held'):
                    raise
                return ReceiverUnavailable(project, error.reason)

            conn.execute('PRAGMA query_only=ON').close()
            conn.execute('BEGIN').close()
            proxy = TurnConnection(conn)
            proxy._set_writer_authorizer(self._transfer_authorizer(turn, project))
            try:
                result = fn(proxy)
            except sqlite3.Error:
                if self._stop_attempt() is not None:
                    raise
                result = ReceiverUnavailable(project, 'read_error')
            callback_returned = True
            return result
        finally:
            try:
                if conn is not None:
                    self._finish_transfer_receiver(project, conn, proxy, transient)
            finally:
                with self._changed:
                    if transient:
                        request.transient = None
                    else:
                        request.receiver = None
                    request.receiver_project = None
                    turn._reading = False
                    if callback_returned and self._stop_attempt() is not None:
                        raise WriterUnavailable('stopped')

    def _finish_transfer_receiver(self, project, conn, proxy, transient):
        failures = {}
        if proxy is not None:
            try:
                proxy._invalidate()
            except BaseException as error:
                failures[project] = error
        failures = self._cleanup_transfer_connections({project: conn}, failures, reset=not transient)
        if transient:
            try:
                self._close_handle(conn)
            except BaseException as error:
                failures.setdefault(project, error)
            if project in failures:
                with self._changed:
                    self._rollback_errors[project] = failures[project]
        elif project in failures:
            self._retire_declared_file(project, conn, failures[project])

    def _read_transient(self, request):
        project = request.project_id
        try:
            conn, members = self._open_guarded(project, purpose='stopped_read')
        except store_layout.LayoutFault as error:
            reason = 'rollback_failed' if error.cause == 'close-unresolved' else 'project_not_served'
            raise _unavailable(reason, error) from error
        with self._lock:
            request.transient = conn
        _require_identity(self._file_path(project), members[-1])
        return conn

    def _finish_declared_read(self, request, conns, original):
        failures = dict(store_layout.rollback_declared(conns))
        for label, binding in request.bindings.items():
            if label in failures or label not in conns:
                continue
            try:
                binding.conn.execute('PRAGMA query_only=OFF').close()
            except BaseException as error:
                failures[label] = error
        for label, failure in failures.items():
            if label in request.bindings:
                self._retire_declared_file(label, conns[label], failure)
            if original is not None:
                original.add_note(f'{label}: declared read cleanup failed: {type(failure).__name__}')
        if request.transient is not None:
            try:
                self._close_handle(request.transient)
            except BaseException as error:
                with self._lock:
                    self._rollback_errors[request.project_id] = error
                raise _unavailable('rollback_failed', error) from error
            finally:
                with self._lock:
                    request.transient = None
        if failures:
            error = next(iter(failures.values()))
            raise _unavailable('rollback_failed', error) from error

    def _run_declared_read(self, request):
        self._phase('dequeued')
        with self._lock:
            if self._declared_read_route(request.project_id) != request.read_route:
                raise WriterUnavailable('project_not_served')
            self._require_declared_bindings(request.bindings)
        conns = {label: binding.conn for label, binding in request.bindings.items()}
        original = None
        try:
            if request.read_route == 'stopped':
                conns[request.project_id] = self._read_transient(request)
            with self._lock:
                self._require_running()
            for conn in conns.values():
                conn.execute('PRAGMA query_only=ON').close()
            for conn in conns.values():
                conn.execute('BEGIN').close()
            self._phase('began')
            self._require_declared_bindings(request.bindings)
            return request.read_fn(MappingProxyType(conns))
        except BaseException as error:
            original = error
            if self._stop_interrupted(error):
                raise WriterUnavailable('stopped') from error
            raise
        finally:
            self._finish_declared_read(request, conns, original)

    def _work(self):
        conn = None
        cause = 'catalogue_unopenable'
        try:
            path = store_layout.catalogue_path(self._root)
            if not path.exists() or path.stat().st_size == 0:
                raise store_layout.LayoutFault('missing')
            identity = _identity(path)
            self._check_store_open()
            if self._store_guard is None:
                conn = (store_layout.open_catalogue(self._root) if self._kind is None
                        else store_layout.open_catalogue(self._root, kind=self._kind))
            else:
                arm = self._store_arm
                conn = store_layout._open_catalogue(self._root, None, admission=(arm.store, arm.project),
                                                    check_admission=self._check_writer_admission)
            _require_identity(path, identity)
            self._catalogue = conn
            self._bindings['catalogue'] = _FileBinding(conn, identity)
            if self._hooks is not None:
                cause = 'start_fault'
                self._hooks.catalogue_opened()
        except BaseException as error:
            if conn is not None:
                try:
                    self._close_handle(conn)
                except BaseException as close_error:
                    error.add_note(f'catalogue close failed: {type(close_error).__name__}')
            with self._changed:
                self._catalogue = None
                self._bindings.pop('catalogue', None)
                if self._startup_state is None:
                    self._start_error = error
                else:
                    self._held_cause = cause
                    self._held_error = error
                    self._close_complete = not self._failed_closes
            return
        finally:
            with self._changed:
                self._started.set()
                self._changed.notify_all()
        while True:
            request = self._queue.get()
            request.ready.wait()
            result = error = None
            try:
                if request.kind == 'close':
                    # The last SQLite handle must be writable to retire WAL and SHM.
                    with self._changed:
                        self._changed.wait_for(lambda: not self._readers)
                    self._close_files()
                    return
                if request.kind == 'join_open':
                    self._join_open(request.join_slot)
                    continue
                if request.kind == 'join_end':
                    self._join_finish(request.join_slot, request.join_error, serve=request.join_serve)
                    continue
                with self._changed:
                    if request.withdrawn:
                        continue
                    if request.join_token is not None and not self._join_authorized(request.join_token):
                        request.error = WriterUnavailable('project_not_served')
                        continue
                    if self._admission_closed():
                        request.error = WriterUnavailable('stopped')
                        continue
                    self._active_request = request
                if request.join_token is not None:
                    result, error = self._run_join_port(request)
                elif request.kind == 'open':
                    self._open(request.project_id)
                elif request.kind == 'project_stop':
                    self._project_stop(request.project_id)
                elif request.kind == 'declared':
                    result = self._run_declared(request)
                elif request.kind == 'hold_release':
                    result, error = self._run_hold_release(request)
                elif request.kind == 'transfer':
                    result = self._run_transfer(request)
                elif request.kind == 'read':
                    result = self._run_declared_read(request)
                else:
                    self._active_project = request.project_id
                    self._conn = self._connections.get(request.project_id)
                    run = self._run_callee if request.kind == 'callee' else self._run_job
                    result, error = run(request.job)
            except BaseException as caught:
                error = caught
                if request.kind == 'close':
                    return
            finally:
                with self._changed:
                    if self._active_request is request:
                        attempt = self._stop_attempt()
                        if attempt is not None and time.monotonic() >= attempt.active:
                            self._publish_stop_outcome(request)
                        self._active_request = None
                    if not request.done.is_set():
                        if request.error is None:
                            request.result, request.error = result, error
                        request.done.set()
                    self._requests.pop(id(request), None)
                    if request.kind == 'project_stop':
                        self._pending_project_stop.discard(request.project_id)
                    self._changed.notify_all()
                self._queue.task_done()

    def _close_files(self):
        for slot in tuple(self._join_slot.values()):
            self._finalize_join(slot)
        for project_id, conn in tuple(self._connections.items()):
            self._close_ledger(project_id, conn)
            del self._connections[project_id]
        if self._catalogue is not None:
            self._close_catalogue(self._catalogue)
        self._catalogue = None
        self._conn = None
        with self._lock:
            self._served.clear()
            self._bindings.clear()
            self._close_complete = True


def _command_exit_unsettled(answer, emit_answer: Callable[[str], None]):
    def emit():
        try:
            # The daemon cannot hold up the bounded exit, even on a full
            # pipe. The caller owns the keyed answer and its emission.
            emit_answer(answer)
        except BaseException:
            pass

    try:
        if answer is not None:
            emission = threading.Thread(target=emit, name='store-command-answer', daemon=True)
            emission.start()
            emission.join(0.1)
    finally:
        os._exit(75)


def record_lifecycle_act(
        root, *, kind: Literal['production', 'isolated'], runtime_instance_id: str,
        act: Literal['stop', 'start'], scope: Literal['store', 'project'],
        project_id: str | None, by: str, emit_answer: Callable[[str], None],
        ) -> Literal['stopped', 'already_stopped', 'not_recorded', 'started',
                     'not_stopped', 'still_stopped', 'not_known']:
    """Record an offline lifecycle act under the caller's existing Store lock."""
    from relay_engine import store_backup

    if act not in {'start', 'stop'}:
        raise ValueError('unsupported lifecycle act')
    record = store_layout.record_stop if act == 'stop' else store_layout.record_start
    answer = None

    def write(conns):
        if (scope not in {'store', 'project'}
                or (scope == 'store') != (project_id is None)):
            raise sqlite3.IntegrityError('stop scope and project do not agree')
        return JobOutcome(True, record(conns['catalogue'], scope, project_id, by=by))

    def read_open(conns):
        return any(row.scope == scope and row.project_id == project_id
                   for row in store_layout.open_stops(conns['catalogue']))

    with store_backup.jobs_lock(root):
        writer = StoreWriter(root, kind=kind, runtime_instance_id=runtime_instance_id)
        try:
            try:
                writer.start()
            except (OSError, sqlite3.Error, store_layout.LayoutFault) as error:
                raise WriterUnavailable('catalogue_unopenable') from error

            try:
                outcome = writer.submit_declared(DeclaredJob(store_steps.Declared('written', {}), write))
            except sqlite3.IntegrityError as error:
                if (act != 'stop'
                        or getattr(error, 'sqlite_errorcode', None) != sqlite3.SQLITE_CONSTRAINT_UNIQUE
                        or "index 'engine_stops_one_open'" not in str(error)):
                    raise
                answer = 'already_stopped'
                return answer
            except WriterUnavailable:
                outcome = JobOutcome(False, None)

            if outcome.commit and not outcome.indeterminate:
                if act == 'stop':
                    answer = 'stopped'
                else:
                    answer = 'started' if outcome.value is not None else 'not_stopped'
            elif act == 'stop' and not outcome.indeterminate:
                answer = 'not_recorded'
            else:
                try:
                    open_row = writer.read_declared(store_steps.Declared('read', {}), read_open)
                except (WriterUnavailable, OSError, sqlite3.Error, store_layout.LayoutFault):
                    answer = 'not_known'
                else:
                    if act == 'stop':
                        answer = 'stopped' if open_row else 'not_recorded'
                    else:
                        answer = 'still_stopped' if open_row else 'not_stopped'
            return answer
        finally:
            try:
                settled = writer.settle_private_io(time.monotonic() + 2)
            except BaseException:
                settled = False
            if not settled:
                _command_exit_unsettled(answer, emit_answer)
