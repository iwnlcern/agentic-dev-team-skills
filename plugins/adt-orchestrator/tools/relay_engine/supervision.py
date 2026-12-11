"""Worker scheduling and stop coordination for registered service components."""

from collections import deque
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
import threading
import time
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable
from uuid import uuid4

from relay_engine import strings
from relay_engine.api_principals import ServicePrincipal

if TYPE_CHECKING:
    from relay_engine.api_writer import StorePort


WORKER_NAMES = (
    "queue_reconcile",
    "queue_question_ingest",
    "queue_notify",
    "queue_lifecycle_ingest",
    "engine_liveness",
    "authority_raisers",
    "xproject_sweep",
)
BACKOFF_CAP_S = 60
STALL_RAISES = 5
HANG_FLOOR_S = 60
WATCHDOG_TICK_S = 1
INBOX_SIZE = 64
INBOX_WAIT_S = 5
THREAD_STALL_S = 60
DELIVER_TIMEOUT_S = 10
ALARM_TITLE = "v3"
ALARM_TEXT = "v3 notifications have stopped. Run adt engine status."
ALARM_DEADLINE_S = 12
_WATCHDOG_WORKERS = frozenset(("queue_reconcile", "queue_question_ingest",
                              "queue_lifecycle_ingest", "engine_liveness"))
_NOT_ANSWERED = object()


def default_clock_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def default_wall_ms() -> int:
    return time.time_ns() // 1_000_000


@dataclass(frozen=True)
class WorkerSpec:
    name: str
    owner: str
    tick_s: int
    first_run_at_start: bool
    run_pass: Callable[..., object]
    failed_deliveries: Callable[[object], int] | None = None
    signal: threading.Event | None = None
    pass_stop: bool = False


@dataclass(frozen=True)
class Heartbeat:
    name: str
    started: bool
    started_ms: int | None
    returned_ms: int | None
    consecutive_raises: int
    last_exception: str | None
    stalled: bool


@dataclass(frozen=True)
class StopReport:
    stragglers: tuple[str, ...]


@dataclass(frozen=True)
class SupervisionStatus:
    workers: tuple[Heartbeat, ...]
    watchdog_last_check_ms: int | None = None
    watchdog_stalled: bool = False
    queue_thread_last_ms: int | None = None
    oldest_entry_age_ms: int | None = None
    queue_thread_stalled: bool = False
    notify_failed_last: int | None = None


@runtime_checkable
class SupervisionQueue(Protocol):
    """Queue dependency supplied by a participating component."""

    def run(self, operation: str, args: Mapping, principal: ServicePrincipal) -> Mapping | object: ...

    def clear_condition(self, principal: ServicePrincipal, item_id: str, kind: str,
                        subkind: str | None, project_id: str | None,
                        condition_key: Mapping | str) -> object:
        """Return an outcome of already_closed, clear_pending, cleared or closed on success."""
        ...

    def open_condition_items(self, principal: ServicePrincipal,
                             project_id: str | None) -> Sequence[object] | object: ...


class _QueueReadiness(Protocol):
    @property
    def ready(self) -> bool: ...


class _RowQueue(SupervisionQueue, Protocol):
    @property
    def runtime(self) -> _QueueReadiness: ...


@dataclass(frozen=True)
class QueueEntry:
    principal: ServicePrincipal
    call: Literal["raise", "clear", "open_items"]
    args: Mapping
    dedupe_key: str
    on_result: Callable[[object], None] | None


@dataclass(frozen=True)
class RowContext:
    operation_ports: Mapping[str, object]
    deliver: Callable[[Sequence[str]], None] | None
    notifier: str
    store: "StorePort"
    queue: _RowQueue | None


@dataclass(frozen=True)
class RowOutput:
    specs: tuple[WorkerSpec, ...]
    queue: SupervisionQueue | None = None
    alarm_argv: Callable[[str, str, str], list[str]] | None = None


ROW_BUILDERS: dict[str, Callable[[RowContext], RowOutput]] = {}


class SupervisionView(Protocol):
    def status(self) -> SupervisionStatus: ...


_views: dict[str, SupervisionView] = {}
_view_lock = threading.Lock()


def install_view(store_id: str, view: SupervisionView) -> None:
    with _view_lock:
        if store_id in _views:
            raise RuntimeError("supervision_view_installed")
        _views[store_id] = view


def view_for(store_id: str) -> SupervisionView | None:
    with _view_lock:
        return _views.get(store_id)


def remove_view(store_id: str) -> None:
    with _view_lock:
        _views.pop(store_id, None)


class _StopWindow(Protocol):
    @property
    def work(self) -> float: ...


@dataclass
class _Worker:
    spec: WorkerSpec
    stop: threading.Event
    heartbeat: Heartbeat
    thread: threading.Thread | None = None
    last_exception_ms: int | None = None
    running_pass: bool = False
    returns: int = 0


@dataclass
class _Stall:
    kind: str
    subkind: str
    key: str
    condition_key: Mapping | str
    operation_key: str
    returns: int
    item_id: str | None = None

    @property
    def dedupe_key(self) -> str:
        return f"{self.subkind}:{self.key}"


def _retry_tick(tick_s: int, consecutive_raises: int) -> int:
    if tick_s >= BACKOFF_CAP_S:
        return tick_s
    exponent = min(consecutive_raises, BACKOFF_CAP_S.bit_length())
    return min(tick_s * (1 << exponent), BACKOFF_CAP_S)


def _collect_rows(outputs: Sequence[RowOutput], registered_owners: Collection[str]):
    specs: dict[str, WorkerSpec] = {}
    queue = None
    alarm_argv = None
    for row in outputs:
        if row.queue is not None:
            if queue is not None:
                raise RuntimeError("row_dependency_twice")
            queue = row.queue
        if row.alarm_argv is not None:
            if alarm_argv is not None:
                raise RuntimeError("row_dependency_twice")
            alarm_argv = row.alarm_argv
        for spec in row.specs:
            if spec.owner not in registered_owners:
                raise RuntimeError("worker_owner_unregistered")
            if spec.name not in WORKER_NAMES or spec.name in specs:
                raise ValueError("worker_name_invalid")
            if type(spec.tick_s) is not int or spec.tick_s <= 0:
                raise ValueError("worker_tick_invalid")
            specs[spec.name] = spec
    return specs, queue, alarm_argv


class Supervisor:
    def __init__(self, *, clock_ms: Callable[[], int], wall_ms: Callable[[], int],
                 tick: Callable[[threading.Event, float], bool],
                 deliver: Callable[[Sequence[str], float], str] | None, notifier: str):
        self._clock_ms = clock_ms
        self._wall_ms = wall_ms
        self._tick = tick
        self._deliver = deliver
        self._notifier = notifier
        self._lock = threading.RLock()
        self._started = False
        self._stopped = False
        self._queue: SupervisionQueue | None = None
        self._alarm_argv: Callable[[str, str, str], list[str]] | None = None
        self._workers: dict[str, _Worker] = {}
        self._notify_failed_last: int | None = None
        self._queue_ready = threading.Condition(self._lock)
        self._inbox: deque[QueueEntry] = deque()
        self._outstanding: dict[tuple[ServicePrincipal, str], tuple[QueueEntry, int]] = {}
        self._queue_thread: threading.Thread | None = None
        self._queue_thread_last_ms: int | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._watchdog_stop = threading.Event()
        self._watchdog_last_check_ms: int | None = None
        self._watchdog_failure: str | None = None
        self._alarm_failure: str | None = None
        self._recovered = False
        self._stalls: dict[str, _Stall] = {}

    def start(self, outputs: Sequence[RowOutput], registered_owners: Collection[str]) -> None:
        with self._lock:
            if self._stopped:
                raise RuntimeError("supervisor_stopped")
            if self._started:
                raise RuntimeError("supervisor_started")
            specs, queue, alarm_argv = _collect_rows(outputs, registered_owners)
            if queue is not None and not isinstance(queue, SupervisionQueue):
                raise TypeError("invalid_supervision_queue")
            workers = {}
            for name, spec in specs.items():
                worker = _Worker(spec, threading.Event(), Heartbeat(name, False, None, None, 0, None, False))
                worker.thread = threading.Thread(target=lambda worker=worker: self._run_worker(worker),
                                                 name=name, daemon=True)
                workers[name] = worker
            self._queue, self._alarm_argv = queue, alarm_argv
            self._workers = workers
            if queue is not None:
                self._queue_thread = threading.Thread(target=self._run_queue,
                                                      name="supervision-queue", daemon=True)
            self._watchdog_thread = threading.Thread(target=self._run_watchdog,
                                                     name="supervision-watchdog", daemon=True)
            self._started = True
            for worker in workers.values():
                worker.thread.start()
            if self._queue_thread is not None:
                self._queue_thread.start()
            self._watchdog_thread.start()

    def status(self) -> SupervisionStatus:
        with self._lock:
            now = self._clock_ms()
            oldest_entry = next(iter(self._outstanding.values()), None)
            oldest = oldest_entry[1] if oldest_entry is not None else None
            last = self._queue_thread_last_ms
            stalled = oldest is not None and now - max(oldest, last if last is not None else oldest) >= (
                THREAD_STALL_S * 1000)
            return SupervisionStatus(
                tuple(worker.heartbeat for worker in self._workers.values()),
                watchdog_last_check_ms=self._watchdog_last_check_ms,
                watchdog_stalled=(self._watchdog_last_check_ms is not None
                                  and now - self._watchdog_last_check_ms >= THREAD_STALL_S * 1000),
                queue_thread_last_ms=last,
                oldest_entry_age_ms=None if oldest is None else now - oldest,
                queue_thread_stalled=stalled,
                notify_failed_last=self._notify_failed_last,
            )

    def post(self, entry: QueueEntry) -> bool:
        key = entry.principal, entry.dedupe_key
        with self._queue_ready:
            if (self._stopped or self._queue_thread is None
                    or len(self._outstanding) >= INBOX_SIZE or key in self._outstanding):
                return False
            self._outstanding[key] = entry, self._clock_ms()
            self._inbox.append(entry)
            self._queue_ready.notify_all()
            return True

    def _run_queue(self) -> None:
        while True:
            with self._queue_ready:
                self._queue_ready.wait_for(lambda: self._stopped or self._inbox)
                if self._stopped:
                    return
                entry = self._inbox.popleft()
            try:
                match entry.call:
                    case "raise":
                        result = self._queue.run("queue.raise", entry.args, entry.principal)
                    case "clear":
                        result = self._queue.clear_condition(entry.principal, **entry.args)
                    case "open_items":
                        result = self._queue.open_condition_items(entry.principal, entry.args["project_id"])
                    case _:
                        raise ValueError("invalid_queue_call")
            except Exception as error:
                result = type(error).__name__
            try:
                if entry.on_result is not None:
                    entry.on_result(result)
            except Exception as error:
                strings.emit("stderr", "reference-line", line=type(error).__name__)
            finally:
                with self._queue_ready:
                    self._outstanding.pop((entry.principal, entry.dedupe_key), None)
                    self._queue_thread_last_ms = self._clock_ms()
                    self._queue_ready.notify_all()

    def _watch_queue(self, principal, call, args, dedupe_key):
        result = []

        def on_result(answer):
            result.append(answer)

        entry = QueueEntry(principal, call, args, dedupe_key, on_result)
        key = principal, dedupe_key

        def finished():
            outstanding = self._outstanding.get(key)
            return self._stopped or outstanding is None or outstanding[0] is not entry

        with self._queue_ready:
            if (self.post(entry) and self._queue_ready.wait_for(finished, INBOX_WAIT_S)
                    and not self._stopped and result):
                return result[0]
            return _NOT_ANSWERED

    def _run_watchdog(self) -> None:
        principal = ServicePrincipal("supervision")
        while not self._watchdog_stop.is_set():
            with self._lock:
                self._watchdog_last_check_ms = self._clock_ms()
            try:
                self._check_workers(principal)
            except Exception as error:
                self._watchdog_failure = type(error).__name__
            if self._tick(self._watchdog_stop, WATCHDOG_TICK_S):
                return

    def _recover_stalls(self, principal: ServicePrincipal) -> bool:
        rows = self._watch_queue(principal, "open_items", {"project_id": None}, "recovery")
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
            return False
        recovered = {}
        for row in rows:
            if row.kind != "notice":
                continue
            key = row.condition_key
            name = None
            if row.subkind == "worker_stalled" and isinstance(key, str) and key in _WATCHDOG_WORKERS:
                name = key
            elif row.subkind == "notifier_unhealthy" and key == "notify_worker":
                name = "queue_notify"
            if name is not None:
                recovered[name] = _Stall("notice", row.subkind, key, row.condition_key,
                                         "", 0, row.item_id)
        for name, stall in recovered.items():
            # Recovery may find a notice raised by this watchdog while the read was refused.
            # Keep its live return fence and any pending operation key.
            self._stalls.setdefault(name, stall)
        return True

    def _alarm(self) -> None:
        if self._deliver is None or self._alarm_argv is None:
            self._alarm_failure = "alarm_unavailable"
            return
        try:
            argv = self._alarm_argv(ALARM_TITLE, ALARM_TEXT, self._notifier)
            outcome = self._deliver(argv, self._clock_ms() / 1000 + ALARM_DEADLINE_S)
        except Exception as error:
            self._alarm_failure = type(error).__name__
        else:
            self._alarm_failure = None if outcome == "delivered" else outcome

    def _check_workers(self, principal: ServicePrincipal) -> None:
        if self._queue is not None and not self._recovered:
            self._recovered = self._recover_stalls(principal)
        for name in dict.fromkeys((*self._workers, *self._stalls)):
            if self._watchdog_stop.is_set():
                return
            if name not in _WATCHDOG_WORKERS and name != "queue_notify":
                continue
            stall = self._stalls.get(name)
            worker = self._workers.get(name)
            ring = False
            with self._lock:
                if worker is not None:
                    beat = worker.heartbeat
                    hung = (worker.running_pass and beat.started_ms is not None
                            and self._clock_ms() - beat.started_ms >=
                            max(5 * worker.spec.tick_s, HANG_FLOOR_S) * 1000)
                    if ((stall is None or worker.returns > stall.returns)
                            and (beat.consecutive_raises >= STALL_RAISES or hung)):
                        ring = name == "queue_notify"
                        if stall is None:
                            subkind = "notifier_unhealthy" if ring else "worker_stalled"
                            key = "notify_worker" if ring else name
                            stall = _Stall("notice", subkind, key, key, str(uuid4()), worker.returns)
                            self._stalls[name] = stall
                        else:
                            # The condition is still open, but the prior worker stall ended.
                            stall.returns = worker.returns
                    ended = stall is not None and worker.returns > stall.returns
                    worker.heartbeat = replace(beat, stalled=stall is not None and not ended)
                else:
                    ended = True
            if stall is None:
                continue
            if ring:
                self._alarm()
            if self._queue is None:
                if ended:
                    del self._stalls[name]
                continue
            if stall.item_id is None:
                args = {
                    "kind": stall.kind, "subkind": stall.subkind, "project_id": None,
                    "condition_key": stall.condition_key, "pins": {}, "actor_address": None,
                    "texts": {"sentence": f"{stall.subkind} {stall.key}"},
                    "operation_key": stall.operation_key,
                }
                result = self._watch_queue(principal, "raise", args, stall.dedupe_key)
                if not isinstance(result, Mapping) or not isinstance(result.get("item_id"), str):
                    continue
                stall.item_id = result["item_id"]
            if ended and self._recovered:
                args = {
                    "item_id": stall.item_id, "kind": stall.kind, "subkind": stall.subkind,
                    "project_id": None, "condition_key": stall.condition_key,
                }
                result = self._watch_queue(principal, "clear", args, stall.dedupe_key)
                if getattr(result, "outcome", None) in ("already_closed", "clear_pending", "cleared", "closed"):
                    del self._stalls[name]

    def begin_stop(self) -> None:
        with self._queue_ready:
            self._stopped = True
            for worker in self._workers.values():
                worker.stop.set()
                if worker.spec.signal is not None:
                    worker.spec.signal.set()
            self._watchdog_stop.set()
            for entry in self._inbox:
                self._outstanding.pop((entry.principal, entry.dedupe_key), None)
            self._inbox.clear()
            self._queue_ready.notify_all()

    def stop(self, attempt: _StopWindow) -> StopReport:
        self.begin_stop()
        with self._lock:
            threads = tuple(worker.thread for worker in self._workers.values())
            if self._watchdog_thread is not None:
                threads += (self._watchdog_thread,)
            if self._queue_thread is not None:
                threads += (self._queue_thread,)
        # The service's hard observer remains independent of this shared join.
        work_ms = int(attempt.work * 1000)
        for thread in threads:
            if thread.is_alive():
                remaining = max(0, work_ms - self._clock_ms()) / 1000
                thread.join(remaining)
        stragglers = tuple(thread.name for thread in threads if thread.is_alive())
        for name in stragglers:
            strings.emit("stderr", "reference-line", line=name)
        return StopReport(stragglers)

    def _run_worker(self, worker: _Worker) -> None:
        spec = worker.spec
        wait_s = 0 if spec.first_run_at_start else spec.tick_s
        retry = False
        while not worker.stop.is_set():
            cause = 'start'
            if wait_s:
                if retry or spec.signal is None:
                    if self._tick(worker.stop, wait_s):
                        break
                    cause = 'retry' if retry else 'tick'
                else:
                    awoke = self._tick(spec.signal, wait_s)
                    cause = 'wake' if awoke else 'tick'
                    spec.signal.clear()
            if worker.stop.is_set():
                break
            with self._lock:
                worker.running_pass = True
                worker.heartbeat = replace(worker.heartbeat, started=True, started_ms=self._clock_ms())
            try:
                now_ms = self._wall_ms()
                if spec.pass_stop:
                    answer = spec.run_pass(now_ms, stop=worker.stop, cause=cause)
                else:
                    answer = spec.run_pass(now_ms)
                if worker.stop.is_set():
                    break
                failed = spec.failed_deliveries(answer) if spec.failed_deliveries is not None else None
            except Exception as error:
                # Report before the stop check and outside the lock: a pass that raises while
                # the serve stops is kept, and a slow sink never blocks a heartbeat read.
                try:
                    strings.report_diagnostic(error)
                except Exception:
                    pass
                if worker.stop.is_set():
                    break
                with self._lock:
                    worker.running_pass = False
                    worker.last_exception_ms = self._wall_ms()
                    raises = worker.heartbeat.consecutive_raises + 1
                    worker.heartbeat = replace(worker.heartbeat, consecutive_raises=raises,
                                               last_exception=type(error).__name__)
                wait_s = _retry_tick(spec.tick_s, raises)
                retry = True
            else:
                with self._lock:
                    worker.running_pass = False
                    worker.returns += 1
                    worker.heartbeat = replace(worker.heartbeat, returned_ms=self._clock_ms(), consecutive_raises=0)
                    if spec.name == "queue_notify":
                        self._notify_failed_last = failed
                wait_s = spec.tick_s
                retry = False
