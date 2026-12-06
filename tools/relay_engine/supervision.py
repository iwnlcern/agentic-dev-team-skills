"""Worker scheduling and stop coordination for registered service components."""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
import threading
import time
from typing import Protocol

from relay_engine import strings


WORKER_NAMES = (
    "queue_reconcile",
    "queue_question_ingest",
    "queue_notify",
    "queue_lifecycle_ingest",
    "engine_liveness",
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
    run_pass: Callable[[int], object]
    failed_deliveries: Callable[[object], int] | None = None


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
    notify_failed_last: int | None = None


class SupervisionQueue(Protocol):
    """Queue dependency supplied by a participating component."""


@dataclass(frozen=True)
class RowContext:
    operation_ports: Mapping[str, object]
    deliver: Callable[[Sequence[str]], None] | None
    notifier: str


@dataclass(frozen=True)
class RowOutput:
    specs: tuple[WorkerSpec, ...]
    queue: SupervisionQueue | None = None
    alarm_argv: Callable[[str, str, str], list[str]] | None = None


ROW_BUILDERS: Mapping[str, Callable[[RowContext], RowOutput]] = {}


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
                 deliver: Callable[[Sequence[str]], None] | None, notifier: str):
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

    def start(self, outputs: Sequence[RowOutput], registered_owners: Collection[str]) -> None:
        with self._lock:
            if self._stopped:
                raise RuntimeError("supervisor_stopped")
            if self._started:
                raise RuntimeError("supervisor_started")
            specs, queue, alarm_argv = _collect_rows(outputs, registered_owners)
            workers = {}
            for name, spec in specs.items():
                worker = _Worker(spec, threading.Event(), Heartbeat(name, False, None, None, 0, None, False))
                worker.thread = threading.Thread(target=lambda worker=worker: self._run_worker(worker),
                                                 name=name, daemon=True)
                workers[name] = worker
            self._queue, self._alarm_argv = queue, alarm_argv
            self._workers = workers
            self._started = True
            for worker in workers.values():
                worker.thread.start()

    def status(self) -> SupervisionStatus:
        with self._lock:
            return SupervisionStatus(tuple(worker.heartbeat for worker in self._workers.values()),
                                     self._notify_failed_last)

    def stop(self, attempt: _StopWindow) -> StopReport:
        with self._lock:
            self._stopped = True
            workers = tuple(self._workers.values())
            for worker in workers:
                worker.stop.set()
        # The service's hard observer remains independent of this shared join.
        work_ms = int(attempt.work * 1000)
        for worker in workers:
            if worker.thread.is_alive():
                remaining = max(0, work_ms - self._clock_ms()) / 1000
                worker.thread.join(remaining)
        stragglers = tuple(worker.spec.name for worker in workers if worker.thread.is_alive())
        for name in stragglers:
            strings.emit("stderr", "reference-line", line=name)
        return StopReport(stragglers)

    def _run_worker(self, worker: _Worker) -> None:
        spec = worker.spec
        wait_s = 0 if spec.first_run_at_start else spec.tick_s
        while not worker.stop.is_set():
            if wait_s and self._tick(worker.stop, wait_s):
                break
            if worker.stop.is_set():
                break
            with self._lock:
                worker.heartbeat = replace(worker.heartbeat, started=True, started_ms=self._clock_ms())
            try:
                answer = spec.run_pass(self._wall_ms())
                if worker.stop.is_set():
                    break
                failed = spec.failed_deliveries(answer) if spec.failed_deliveries is not None else None
            except Exception as error:
                if worker.stop.is_set():
                    break
                with self._lock:
                    worker.last_exception_ms = self._wall_ms()
                    raises = worker.heartbeat.consecutive_raises + 1
                    worker.heartbeat = replace(worker.heartbeat, consecutive_raises=raises,
                                               last_exception=type(error).__name__)
                wait_s = _retry_tick(spec.tick_s, raises)
            else:
                with self._lock:
                    worker.heartbeat = replace(worker.heartbeat, returned_ms=self._clock_ms(), consecutive_raises=0)
                    if spec.name == "queue_notify":
                        self._notify_failed_last = failed
                wait_s = spec.tick_s
