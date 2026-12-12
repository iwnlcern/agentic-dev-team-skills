"""Explicit foreground API serving for one project, with bounded request reads."""
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, closing
from dataclasses import asdict, dataclass, replace
import errno
import fcntl
import functools
import hashlib
import io
import json
import os
from pathlib import Path
import select
import signal
import socket
import sqlite3
import stat
import sys
import threading
import time
import uuid

from relay_engine import api_compose, api_platform, api_protocol, api_registry, api_schema
from relay_engine import api_wire, api_writer, api_xproject, catalogue, delivery_state, errors, lifecycle_paths, owner_start
from relay_engine import approval_seal, approvals, seal_renderer, seal_wiring
from relay_engine import authority_row, engine_liveness_row, store_layout, store_steps, strings, supervision, version
from relay_engine.seal_files import ExclusionKilled, ExclusionStopped
from relay_engine.api_compose import ApiComponent
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.api_protocol import ComponentRefusal
from relay_engine.api_relay_reads_service import RelayReadsService
from relay_engine.api_submit import ServiceContext
from relay_engine.api_terminal import register_port_acts
from relay_engine.api_writer import JoinPort, StoreWriter, UndeclaredFile, WriterHooks, WriterUnavailable
from relay_engine.operator_queue import ingest, notifier, records, saga

REQUEST_BUDGET_UNBOUND = 16384
REQUEST_BUDGET_BOUND = 262144
MAX_CONNECTIONS = 128
QUEUE_INTERVAL = 1.0
NOTIFIER_ACK_WINDOW_S = 30
_ALPHA_SUPERVISION_ROWS = (('engine_liveness', 'platform'), ('authority', 'authority'),
                           ('xproject_sweep', 'platform'))
BRIDGE_STOP_DRAIN = 0.25
QueueNotifier = tuple[str, Callable[[list[str]], None]]


class _ServiceSealRenderer(seal_renderer.SealRenderer):
    # The Store catalogue does not contain approval records.
    def catalogue_opened(self):
        pass

    def catalogue_closing(self, *, deadline=None):
        return True


@dataclass(frozen=True)
class TerminalRegistrationContext(ServiceContext):
    """Supply the running service's dispatcher to its trusted port factories."""
    dispatch: Callable
    arm_lifecycle_stop: Callable[[], None] | None = None
    post: Callable = lambda _entry: False  # Alpha stand-in until supervision installs its post.

    def dispatch_terminal(self, operation: str, principal: OperatorPrincipal,
                          args: Mapping) -> Mapping | ComponentRefusal:
        connected = self.dispatch(api_protocol.initial_connection_state(), api_wire.ApiRequest(
            '1', 'protocol.connect', {'supported': {'min': '3.0', 'max': '3.0'}}))
        if connected.state.phase != 'connected':
            return ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
        response = self.dispatch(connected.state, api_wire.ApiRequest('2', operation, args),
                                 principal=principal).response
        if 'error' in response:
            error = response['error']
            cause = dict(error['cause'])
            kind = cause.pop('kind')
            return ComponentRefusal(error['code'], kind, cause or None)
        return response['result']


@dataclass(frozen=True)
class _StopAttempt:
    origin: float

    @property
    def active(self):
        return self.origin + 1.5

    @property
    def work(self):
        return self.origin + 3.0

    @property
    def diagnostic(self):
        return self.origin + 3.5

    @property
    def hard(self):
        return self.origin + 4.0


@dataclass(frozen=True)
class _RetirementReceipt:
    attempt: _StopAttempt
    holder: tuple[int, int] | None


class _NotifierGate:
    def __init__(self, writer_fd):
        self._writer_fd = writer_fd
        self._closing = {}
        self._outcome = None

    @property
    def released(self):
        return self._outcome is True

    def retire(self):
        # A Python signal handler can interrupt the close owner on its own
        # thread. A second caller must never wait here, even to publish a wake.
        owner = object()
        if self._closing.setdefault('owner', owner) is not owner:
            return
        try:
            os.close(self._writer_fd)
        except OSError:
            self._outcome = False
        else:
            self._outcome = True

    def wait_released(self, deadline):
        # Only ordinary retirement callers wait. Polling keeps the publisher
        # free of locks and avoids adding a descriptor to the signal path.
        while True:
            outcome = self._outcome
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if outcome is not None:
                return outcome
            if not self._closing:
                return False
            time.sleep(min(0.001, remaining))


class _ForegroundRegistry:
    def __init__(self):
        self.lock = threading.Lock()
        self.owner = None
        self.others = set()
        self.reader = None

    def discard(self, entry):
        if self.owner is entry:
            self.owner = None
        else:
            self.others.discard(entry)


_foreground_registry = _ForegroundRegistry()
_fork_isolation_failed = False


def _close_signal_pipe(read_fd, write_fd, *, forked=False):
    global _fork_isolation_failed
    try:
        current = signal.set_wakeup_fd(-1)
        if current != write_fd:
            signal.set_wakeup_fd(current)
            if forked:
                return True
    except (OSError, ValueError):
        if forked:
            # The child may inherit a held stderr lock. Do not write before exec.
            _fork_isolation_failed = True
        return False
    os.close(write_fd)
    os.close(read_fd)
    return True


def _start_signal_reader(epoch, registry):
    if registry.reader is not None:
        return 'reader_bound'
    try:
        read_fd, write_fd = os.pipe()
    except OSError:
        return 'pipe_failed'
    try:
        os.set_blocking(write_fd, False)
    except OSError:
        os.close(write_fd)
        os.close(read_fd)
        return 'pipe_failed'

    def release(reason):
        return reason if _close_signal_pipe(read_fd, write_fd) else 'unwind_incomplete'

    try:
        prior = signal.set_wakeup_fd(write_fd, warn_on_full_buffer=False)
    except (OSError, ValueError):
        return release('wakeup_failed')
    if prior != -1:
        try:
            signal.set_wakeup_fd(prior)
        except (OSError, ValueError):
            return 'unwind_incomplete'
        os.close(write_fd)
        os.close(read_fd)
        return 'foreign_wakeup_fd'

    def read_signals():
        while data := os.read(read_fd, 4096):
            if signal.SIGTERM in data or signal.SIGINT in data:
                epoch._observed_signal(time.monotonic())

    fork_state = threading.local()

    def before():
        if _foreground_registry is registry and registry.reader is epoch:
            registry.lock.acquire()
            fork_state.acquired = True

    def after_in_parent():
        if getattr(fork_state, 'acquired', False):
            fork_state.acquired = False
            registry.lock.release()

    def after_in_child():
        global _foreground_registry
        if getattr(fork_state, 'acquired', False):
            fork_state.acquired = False
            _foreground_registry = _ForegroundRegistry()
            _close_signal_pipe(read_fd, write_fd, forked=True)

    try:
        os.register_at_fork(before=before, after_in_parent=after_in_parent,
                            after_in_child=after_in_child)
    except (OSError, RuntimeError, ValueError):
        return release('fork_hook_failed')
    reader = threading.Thread(target=read_signals, name='adt-signal-reader', daemon=True)
    try:
        reader.start()
    except RuntimeError:
        return release('reader_failed')
    registry.reader = epoch
    epoch.signal_ingress = 'wakeup'
    return None


class _ForegroundEpoch:
    def __init__(self, fence_writer, *, process_owner=False):
        self._initial = {}
        self._ready_acknowledged = False
        self._stop = {}
        self.notifier_gate = None
        self._terminal = {}
        # The clean-retirement seal stays at zero even for a clean signal stop.
        # Only the writer's successful settle changes the hard observer's status.
        self._requested_exit_status = 0
        self._settled_exit_status = None
        self._signal_observed = False
        self._writer_report_started = False
        self._writer_settle_returned = False
        self._finished = False
        self.retiring = False
        self.holder = None
        self._fence_writer = fence_writer
        self._stopped = threading.Event()
        self._fence_complete = False
        self._process_owner = process_owner
        self._cancelled = False
        self.signal_ingress = 'handler'
        self.signal_ingress_reason = None
        self._acquired = {}
        self._pid = os.getpid()
        self._pipe_lock = threading.RLock()
        try:
            self.read_fd, self._write_fd = os.pipe()
            self._acquired['pipe'] = (self._write_fd, self.read_fd)
            os.set_blocking(self._write_fd, False)
            self._wake_pipe = io.FileIO(self._write_fd, 'wb')
            self._acquired['pipe'] = (self._wake_pipe, self.read_fd)
            self._observer = threading.Thread(target=self._observe, name='adt-stop-observer', daemon=True)
            self._start_worker('observer', self._observer)
            self._fencer = threading.Thread(target=self._begin_retirement, name='adt-store-fence', daemon=True)
            self._start_worker('fencer', self._fencer)
        except BaseException:
            self._cancel()
            raise

    def _start_worker(self, role, worker):
        worker.start()
        self._acquired[role] = worker

    def _cancel(self):
        if (fencer := self._acquired.get('fencer')) is not None:
            self._cancelled = True
            self._stopped.set()
            fencer.join()
        if (observer := self._acquired.get('observer')) is not None:
            self._finished = True
            self._wake()
            observer.join()
        self._close_wake_pipe()

    def _close_wake_pipe(self):
        with self._pipe_lock:
            if (pipe := self._acquired.pop('pipe', None)) is not None:
                write_end, read_fd = pipe
                if isinstance(write_end, int):
                    os.close(write_end)
                else:
                    write_end.close()
                os.close(read_fd)

    @property
    def finished(self):
        return self._finished

    @property
    def attempt(self):
        return self._stop.get('attempt')

    @property
    def admission_closed(self):
        return 'attempt' in self._stop

    def install_notifier_gate(self, gate):
        if self.notifier_gate is not None:
            gate.retire()
            return False
        self.notifier_gate = gate
        if self.admission_closed:
            gate.retire()
            return False
        return True

    def enter_stop(self):
        attempt = self.publish_stop(time.monotonic())
        self._retire_notifier_gate()
        return attempt

    def _observed_signal(self, now):
        if not self.finished:
            self._signal_observed = True
            self.publish_stop(now)
            self._retire_notifier_gate()

    def _retire_notifier_gate(self):
        gate = self.notifier_gate
        if gate is not None:
            gate.retire()

    def wait_for_attempt(self):
        self._stopped.wait()
        return self.attempt

    def _wake(self):
        # A fork child may have inherited this lock from a vanished thread.
        if os.getpid() != self._pid:
            return
        with self._pipe_lock:
            pipe = self._acquired.get('pipe')
            if pipe is not None and not isinstance(pipe[0], int):
                # FileIO is unbuffered. A full pipe already carries a wake.
                self._wake_pipe.write(b'\x00')

    def publish_stop(self, observed_at):
        offered = _StopAttempt(observed_at)
        attempt = self._stop.setdefault('attempt', offered)
        self._initial.setdefault('winner', attempt)
        self._wake()
        return attempt

    def claim_ready_publication(self):
        # Claim publication before filesystem I/O. STOP and the hard observer
        # never wait for the publisher to finish that I/O.
        return self._initial.setdefault('winner', 'ready') == 'ready' and not self.admission_closed

    def acknowledge_ready(self):
        self._ready_acknowledged = self._initial.get('winner') == 'ready' and not self.admission_closed
        return self._ready_acknowledged

    def admits(self):
        return self._ready_acknowledged and not self.admission_closed

    def try_seal_clean(self, receipt):
        attempt = receipt.attempt
        if self.attempt is attempt and self.holder == receipt.holder and time.monotonic() < attempt.hard:
            return self._terminal.setdefault('status', 0) == 0
        return False

    def _observe(self):
        while not self._finished:
            attempt = self.attempt
            if attempt is not None and not self._stopped.is_set():
                self._stopped.set()
            remaining = None if attempt is None else max(0, attempt.hard - time.monotonic())
            if _poll_ready(self.read_fd, select.POLLIN, remaining):
                os.read(self.read_fd, 4096)
            if not self._finished and attempt is not None and time.monotonic() >= attempt.hard:
                self.seal_at_hard_cutoff(attempt)

    def _begin_retirement(self):
        self._stopped.wait()
        if not self._cancelled:
            self._fence_complete = self._fence_writer(self.attempt)

    def join_fencer(self, attempt):
        self._fencer.join(max(0, attempt.work - time.monotonic()))
        return not self._fencer.is_alive() and self._fence_complete

    def seal_at_hard_cutoff(self, attempt):
        if self.attempt is attempt:
            sealed = self._terminal.setdefault('status', 75)
            status = self._settled_exit_status
            os._exit(sealed if status is None else status)

    def finish(self):
        self._finished = True
        self._wake()
        self._observer.join()
        self._close_wake_pipe()


def shown_path(path):
    """An absolute path as the words show it, or its rejected form."""
    absolute = os.path.abspath(path)
    if strings._is_show_absolute(absolute):
        return absolute
    raw = os.fsencode(absolute)
    return strings.rejected_value(hashlib.sha256(raw).hexdigest()[:12], len(raw))


class ServiceStartRefused(Exception):
    def __init__(self, reason: str, *, project=None, entry: str | None = None,
                 runtime: str | None = None, base: str | None = None):
        if reason not in {'store_locked', 'ledger_unavailable', 'port_missing',
                          'port_unrouted', 'runtime_dir_unsafe', 'bridge_port_unavailable',
                          'store_held', 'start_fault', 'catalogue_unopenable',
                          'console_page_unavailable', 'seal_install_incomplete',
                          'seal_root_required', 'seal_root_not_allowed'}:
            raise ValueError('unknown service start refusal')
        if entry is not None and (reason != 'console_page_unavailable' or entry not in (
                'relay_engine/console_page/index.html',
                'relay_engine/console_page/page.js',
                'relay_engine/console_page/page.css')):
            raise ValueError('invalid page entry')
        if any(value is not None and (reason != 'runtime_dir_unsafe' or type(value) is not str)
               for value in (runtime, base)) or (runtime is not None and base is not None):
            raise ValueError('invalid runtime folder')
        self.reason = reason
        self.project = project
        self.entry = entry
        self.runtime = runtime
        self.base = base
        super().__init__(reason if entry is None else f'{reason}: {entry}')


class _DiscoveryConnection:
    def __init__(self, path):
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self._socket.settimeout(BRIDGE_STOP_DRAIN)
            self._socket.connect(path)
        except BaseException:
            self.close()
            raise

    def exchange(self, frame):
        self._socket.sendall(frame)
        prefix = ApiService._exact(self._socket, 4)
        if prefix is None:
            raise ConnectionError('discovery closed')
        body = ApiService._exact(self._socket, int.from_bytes(prefix, 'big'))
        if body is None:
            raise ConnectionError('discovery closed')
        return prefix + body

    def close(self):
        self._socket.close()


def _poll_ready(fd, event, timeout):
    poller = select.poll()
    poller.register(fd, event)
    ready = poller.poll(None if timeout is None else timeout * 1000)
    for _fd, flags in ready:
        if flags & select.POLLNVAL:
            raise OSError(errno.EBADF, os.strerror(errno.EBADF))
        # Let the I/O operation handle EOF or the descriptor's own error.
        if flags & (event | select.POLLHUP | select.POLLERR):
            return True
    return False


def _read_idle_receipt(fd, *, deadline, stopping=lambda: False):
    with os.fdopen(fd, 'rb', buffering=0) as pipe:
        if not stat.S_ISFIFO(os.fstat(pipe.fileno()).st_mode):
            raise store_layout.LayoutFault('idle-receipt-invalid')
        os.set_blocking(fd, False)
        data = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or stopping():
                raise store_layout.LayoutFault('idle-receipt-expired')
            if not _poll_ready(fd, select.POLLIN, min(remaining, 0.05)):
                continue
            part = os.read(fd, store_layout._IDLE_RECEIPT_LIMIT + 1 - len(data))
            if not part:
                return store_layout._decode_idle_receipt(bytes(data))
            data.extend(part)
            if len(data) > store_layout._IDLE_RECEIPT_LIMIT:
                raise store_layout.LayoutFault('idle-receipt-invalid')


def _write_private_frame(fd, frame, deadline):
    with os.fdopen(fd, 'wb', buffering=0) as pipe:
        if not stat.S_ISFIFO(os.fstat(pipe.fileno()).st_mode):
            raise store_layout.LayoutFault('private-output-invalid')
        os.set_blocking(fd, False)
        pending = memoryview(frame)
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not _poll_ready(fd, select.POLLOUT, remaining):
                raise store_layout.LayoutFault('private-output-expired')
            pending = pending[os.write(fd, pending):]


def _verify_recovery_publications(guard, arm, snapshot):
    """Classify and withdraw only the original reaped epoch's publications."""
    guard._current(arm)
    if (not isinstance(snapshot, dict) or set(snapshot) != {'arm', 'runtime', 'members', 'locator'}
            or snapshot['arm'] != json.loads(store_layout._canonical_frame(asdict(arm)))):
        raise store_layout.LayoutFault('publication-unresolved')
    members = snapshot['members']
    if (not isinstance(members, dict) or not {'api.sock', 'ready.json'} <= members.keys()
            or not members.keys() <= {'api.sock', 'ready.json', 'ready.pending', 'open.html'}):
        raise store_layout.LayoutFault('publication-unresolved')
    try:
        with ExitStack() as stack:
            runtime = lifecycle_paths._open_directory(stack, arm.owner.runtime)
            expected = snapshot['runtime']
            if list(store_layout._inode(os.fstat(runtime))) != expected:
                raise ValueError('changed runtime')
            if set(os.listdir(runtime)) - members.keys():
                raise ValueError('unexpected runtime member')
            entries = [(runtime, name, identity, name == 'api.sock') for name, identity in members.items()]
            entries.append((guard._root_fd, lifecycle_paths._LIVE_LOCATOR, snapshot['locator'], False))

            def checked(parent, name, identity, is_socket):
                if (not isinstance(identity, list) or len(identity) != 2
                        or any(type(part) is not int for part in identity)):
                    raise ValueError('invalid identity')
                try:
                    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    return False
                if is_socket:
                    current = store_layout._inode(info)
                    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
                        raise ValueError('wrong endpoint')
                else:
                    current = store_layout._owned_inode(info)
                if list(current) != identity:
                    raise ValueError('changed publication')
                return True

            remnants = [entry for entry in entries if checked(*entry)]
            if any(entry[-1] for entry in remnants):
                path = str(Path(arm.owner.runtime) / 'api.sock')
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as observer:
                    observer.settimeout(0.25)
                    try:
                        observer.connect(path)
                    except ConnectionRefusedError:
                        pass
                    else:
                        raise ValueError('live endpoint')
            guard._current(arm)
            if list(store_layout._inode(os.stat(arm.owner.runtime, follow_symlinks=False))) != expected:
                raise ValueError('changed runtime')
            for entry in remnants:
                if checked(*entry):
                    os.unlink(entry[1], dir_fd=entry[0])
            if any(checked(*entry) for entry in entries):
                raise ValueError('publication remains')
            guard._current(arm)
    except (OSError, ValueError, TypeError, lifecycle_paths.HeldMetadataUnavailable) as error:
        raise store_layout.LayoutFault('publication-unresolved') from error
    evidence = store_layout._canonical_frame({'original': snapshot, 'retired': True})
    return guard._retain_recovery_publication(arm, evidence)


class ApiService:
    def __init__(self, store_root: str, *, clock: Callable[[], int],
                 components: Sequence[ApiComponent] | None = None,
                 bridge_port: int | None = None,
                 queue_notifier: QueueNotifier | None = None,
                 admission=None, idle_fd=None, retirement_fd=None, notifier_setup=None,
                 notifier_mode=None, startup_socket=None,
                 writer_hooks: WriterHooks | None = None,
                 seal_root: Path | None = None,
                 project_join: Callable[[JoinPort, str], None] | None = None,
                 stop_report: Callable[[str | None, float, tuple[int, int] | None, str, float, str], None] | None = None):
        self._requested_store_root = Path(store_root)
        self.store_root = str(self._requested_store_root.resolve())
        self.clock = clock
        self.components = None if components is None else tuple(components)
        self.bridge_port = bridge_port
        self.queue_notifier = queue_notifier
        self._notifier_custodian = None
        self._admission = admission
        self._admission_unresolved = False
        self._start_identity_proved = False
        if seal_root is not None and writer_hooks is not None:
            raise ValueError('seal renderer owns writer hooks')
        self._writer_hooks = writer_hooks
        self._seal_root = seal_root
        self._isolated_seal = seal_root is not None and not approval_seal._same_root(
            Path(self.store_root), store_layout.production_root().resolve())
        self._seal_install = None
        self._seal_renderer = None
        self._seal_custody = None
        self._seal_tick_stop = threading.Event()
        self._project_join = project_join
        self._join_tickets = {}
        self._early_admission_members = None
        self._idle_fd = idle_fd
        self._retirement_fd = retirement_fd
        self._writer_start_refused = False
        self._start_refused_after_writer = False
        self._startup_socket = startup_socket
        self._notifier_setup = notifier_setup
        if notifier_mode not in (None, 'off', 'configured'):
            raise ValueError('invalid notifier mode')
        self._notifier_mode = notifier_mode or ('configured' if bridge_port is not None else 'off')
        if self._notifier_mode == 'off':
            self.queue_notifier = None
            self._notifier_setup = None
        self._guard = None
        self._owned_arm = None
        self._retired_admission = None
        self._locator_inode = None
        self._checkpointing = False
        self._stop_report = stop_report
        self._instance_id = None
        self.writer = None
        self._bridge = None
        self._queue = None
        self._supervisor: supervision.Supervisor | None = None
        self._supervision_store_id: str | None = None
        self._notify_lock = threading.Lock()
        self._notify_thread = None
        self._notify_error = None
        self._runtime_inode = None
        self._runtime_lock = None
        self._runtime_files = {}
        self.ready_path = None
        self.socket_path = None
        self.runtime_dir = None
        self._listener = None
        self._lock_fd = None
        self._stopping = threading.Event()
        self._request_stop = threading.local()
        self._lifecycle_stop_lock = threading.Lock()
        self._lifecycle_stop_started = False
        self._signal_requested = False
        self._condition = threading.Condition()
        self._clients: dict[socket.socket, str] = {}
        self._threads = set()
        self._delivery_store_id: str | None = None
        self._signals = {}
        self._signals_orphaned = False
        self._installing_foreground_signals = False
        self._pending_foreground_signal = None
        self._foreground_reservation = None
        self._stop_lock = threading.Lock()
        self._foreground = None
        self._acceptor_running = False
        self._lock_identity = None

    def _install_signals(self):
        if threading.current_thread() is threading.main_thread() and not self._signals:
            for name in (signal.SIGTERM, signal.SIGINT):
                previous = signal.getsignal(name)
                signal.signal(name, self._signal)
                self._signals[name] = previous

    def _restore_signals(self):
        if threading.current_thread() is threading.main_thread():
            for name, handler in self._signals.items():
                signal.signal(name, handler)
            self._signals.clear()
            self._signals_orphaned = False

    def arm_foreground(self, *, process_owner: bool = False) -> None:
        """Arm a foreground service.

        Any-thread stop ingress is only for the one engine serve process owner
        (process_owner=True). Other arms, including in-process test arms, rely
        on the main-thread signal handler.
        """
        registry = _foreground_registry
        reservation = object()
        with registry.lock:
            reason = None
            if process_owner and threading.current_thread() is not threading.main_thread():
                reason = 'owner_off_main'
            elif registry.owner is not None or (process_owner and registry.others):
                reason = 'live_epoch'
            elif self._foreground is not None:
                return
            elif self._foreground_reservation is not None:
                reason = 'live_epoch'
            else:
                for signum in (signal.SIGTERM, signal.SIGINT):
                    handler = signal.getsignal(signum)
                    if (getattr(handler, '__func__', None) is ApiService._signal
                            and handler.__self__._signals_orphaned):
                        reason = 'stale_handler'
                        break
            if reason is not None:
                raise RuntimeError(f'foreground arm conflict: {reason}')
            if process_owner:
                registry.owner = reservation
            else:
                registry.others.add(reservation)
            self._foreground_reservation = reservation

        epoch = None
        self._installing_foreground_signals = True
        had_signals = bool(self._signals)
        try:
            epoch = _ForegroundEpoch(self._fence_writer, process_owner=process_owner)
            self._install_signals()
        except BaseException:
            try:
                if not had_signals:
                    self._restore_signals()
            finally:
                if epoch is not None:
                    epoch._cancel()
                self._pending_foreground_signal = None
                self._installing_foreground_signals = False
                with registry.lock:
                    registry.discard(reservation)
                    self._foreground_reservation = None
            raise
        with registry.lock:
            registry.discard(reservation)
            if process_owner:
                registry.owner = epoch
            else:
                registry.others.add(epoch)
            self._foreground_reservation = None
            self._foreground = epoch
        self._installing_foreground_signals = False
        if self._pending_foreground_signal is not None:
            now, self._pending_foreground_signal = self._pending_foreground_signal, None
            epoch._observed_signal(now)
        if process_owner:
            epoch.signal_ingress_reason = _start_signal_reader(epoch, registry)

    def _fence_writer(self, attempt):
        writer = self.writer
        fenced = writer is None or writer.fence_for_stop(attempt)
        custody = self._seal_custody
        return (custody is None or custody.close(attempt.work)) and fenced

    def _admits(self):
        return (not self._checkpointing and not self.is_stopping()
                and (self._foreground is None or self._foreground.admits()))

    def _take_lock(self):
        try:
            expected = None if self._admission is None else self._admission[0].lock
            self._guard = store_layout.IncumbentGuard.acquire(self.store_root, expected_lock=expected)
        except store_layout.LayoutFault as error:
            if error.cause == 'store-locked':
                raise ServiceStartRefused('store_locked') from None
            raise
        self._lock_fd = self._guard._lock_fd
        self._lock_identity = self._guard.lock_identity
        if self._foreground is not None:
            self._foreground.holder = self._lock_identity

    def _prepare_admission(self):
        if self._idle_fd is not None:
            fd, self._idle_fd = self._idle_fd, None
            try:
                self._admission = _read_idle_receipt(fd, deadline=time.monotonic() + 2,
                                                    stopping=self.is_stopping)
            except (OSError, ValueError) as error:
                raise store_layout.LayoutFault('idle-receipt-invalid') from error
        if not self.is_stopping():
            self._take_lock()

    def _check_startup(self, idle):
        guard = self._guard
        canonical_production = owner_start._production_root()
        production_path = guard._path == canonical_production
        if production_path != (self._requested_store_root == canonical_production):
            raise store_layout.LayoutFault('startup-unverified')
        if not production_path:
            try:
                canonical_identity = store_layout._inode(canonical_production.lstat())
            except FileNotFoundError:
                pass
            except OSError as error:
                raise store_layout.LayoutFault('startup-unverified') from error
            else:
                if canonical_identity == guard._root_identity:
                    raise store_layout.LayoutFault('startup-unverified')
        startup_socket, self._startup_socket = self._startup_socket, None
        if production_path != (startup_socket is not None):
            raise store_layout.LayoutFault('startup-unverified')
        if not production_path:
            return 'isolated', None
        try:
            startup = owner_start.verify_service_start(startup_socket, guard, idle, self.bridge_port)
        except owner_start.StartupRefused as error:
            raise store_layout.LayoutFault(error.reason) from error
        return 'production', startup

    def _preflight_catalogue_kind(self, idle, expected_kind):
        guard = self._guard
        guard._current(idle)
        members = guard._member_identities(idle.project)
        if self.is_stopping():
            return None
        try:
            path = store_layout.catalogue_path(guard._path)
            with closing(store_layout._immutable_incumbent_read(path)) as protected:
                if self.is_stopping():
                    return None
                catalogue._require_matching(protected)
                with closing(protected.execute('SELECT kind FROM catalogue_identity')) as kinds:
                    kind = kinds.fetchmany(2)
        except (sqlite3.Error, ValueError, errors.EngineError) as error:
            raise store_layout.LayoutFault('protected-read-unproved') from error
        if self.is_stopping():
            return None
        self._check_idle_members(idle, members)
        if kind != [(expected_kind,)]:
            raise store_layout.LayoutFault('wrong-kind')
        return members

    def _check_idle_members(self, idle, members):
        self._guard._current(idle)
        if self._guard._member_identities(idle.project) != members:
            raise store_layout.LayoutFault('member-changed')

    def _capture_recovery_checkpoint(self, armed, settled_operation):
        if (self._checkpointing or self.is_stopping() or self._owned_arm != armed
                or armed.owner.notifier != 'off' or self.writer is None or self._locator_inode is None):
            raise store_layout.LayoutFault('operation-unproved')
        self._checkpointing = True
        if not self.writer.settle_private_io(time.monotonic() + 2, checkpoint=True) or self.is_stopping():
            raise store_layout.LayoutFault('operation-unproved')
        if self._inode(self.runtime_dir) != self._runtime_inode:
            raise store_layout.LayoutFault('publication-unresolved')
        members = dict(self._runtime_files)
        if (any(self._inode(self.runtime_dir / name) != identity for name, identity in members.items())
                or self._inode(Path(self.store_root) / lifecycle_paths._LIVE_LOCATOR) != self._locator_inode):
            raise store_layout.LayoutFault('publication-unresolved')
        checkpoint = self._guard._checkpoint(armed, settled_operation)
        snapshot = {'arm': asdict(armed), 'runtime': self._runtime_inode,
                    'members': members, 'locator': self._locator_inode}
        if self.is_stopping() or self.writer._checkpoint_reentry:
            raise store_layout.LayoutFault('operation-unproved')
        return checkpoint, snapshot

    def _publish_locator(self):
        arm = self._owned_arm
        ready = self.runtime
        payload = store_layout._canonical_frame({
            'arm': asdict(arm), 'instance': self._instance_id, 'runtime': self._runtime_inode,
            'ready': self._runtime_files['ready.json'], 'socket': self._runtime_files['api.sock'],
            'build': ready.build_id, 'schema': self._schema_digest,
        })
        parent = self._guard._root_fd
        name = lifecycle_paths._LIVE_LOCATOR
        temp = name + '.' + arm.owner.epoch
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, 'wb') as target:
                identity = store_layout._inode(os.fstat(target.fileno()))
                target.write(payload)
                target.flush()
                self._guard._current(arm)
                if self.is_stopping():
                    return
                os.link(temp, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                self._locator_inode = identity
        finally:
            os.unlink(temp, dir_fd=parent)

    def _start_seal(self):
        if self._seal_root is None or self._seal_install is not None:
            return
        def report(entry):
            strings.report_diagnostic(RuntimeError(f'approval seal: {entry.cause}'))

        custody = self._seal_custody = seal_wiring.TmutilCustody(stopping=self.is_stopping)
        try:
            with ExitStack() as scope:
                installed = scope.enter_context(approval_seal.install_for_root(
                    self._seal_root, clock_ms=self.clock, report=report))
                self._seal_tick_stop.clear()
                renderer = _ServiceSealRenderer(
                    installed, store_root=self.store_root,
                    open_reader=store_layout.open_ledger_readonly,
                    events_after=approvals.events_after, clock_ms=self.clock,
                    tick=lambda seconds: not self._seal_tick_stop.wait(seconds),
                    wait=threading.Event.wait, bound_s=2)
                installed.attach_renderer(renderer)
                run = custody.run_isolated if self._isolated_seal else custody.run
                exclusion = seal_wiring.apply_exclusion(self._seal_root, run)
                if exclusion != 'excluded':
                    strings.report_diagnostic(RuntimeError(f'approval seal exclusion: {exclusion}'))
                renderer.start()
                self._writer_hooks = self._seal_renderer = renderer
                self._seal_install = scope.pop_all()
        except (ExclusionStopped, ExclusionKilled):
            if not self.is_stopping():
                raise
        except Exception as error:
            raise ServiceStartRefused('seal_install_incomplete') from error

    def _stop_seal(self, deadline):
        if self._seal_install is None:
            return
        self._seal_tick_stop.set()
        try:
            closed = self._seal_renderer.stop(deadline)
        except Exception:
            closed = False
        if not closed:
            strings.report_diagnostic(OSError('approval seal retirement incomplete'))
            return
        self._seal_install.close()
        self._seal_install = self._seal_renderer = self._writer_hooks = None

    def start(self) -> str | None:
        if self._listener is not None:
            return self.ready_path
        page_files: Mapping[str, bytes] = {}
        if self.bridge_port is not None and not self.is_stopping():
            from relay_engine import api_operator_bridge

            page_files = api_operator_bridge.load_page_files(
                str(api_operator_bridge._PAGE_DIRECTORY.parent))
        build_id = version.fingerprint(Path(__file__).resolve().parents[1])
        if not os.path.isdir(self.store_root):
            raise store_layout.LayoutFault('missing')
        if (self._admission is None and self._idle_fd is None
                and not store_layout.catalogue_path(self.store_root).is_file()):
            raise store_layout.LayoutFault('missing')
        if self.is_stopping():
            return None
        startup_channel = None
        try:
            self._start_seal()
            if self.is_stopping():
                epoch = self._foreground
                if epoch is None:
                    self.stop()
                else:
                    attempt = epoch.attempt
                    with self._stop_lock:
                        self._stop_seal(None if attempt is None else attempt.work)
                return None
            self._prepare_admission()
            if self.is_stopping():
                if self._foreground is None:
                    self.stop()
                return None
            if self._admission is None:
                raise store_layout.LayoutFault('idle-unverified')
            idle, proof = self._admission
            self._admission = None
            self._guard.verify_idle(idle, proof)
            expected_kind, startup = self._check_startup(idle)
            if startup is not None:
                verified_startup, startup_channel, startup_deadline = startup
            if self.is_stopping():
                return None
            preflight_members = self._preflight_catalogue_kind(idle, expected_kind)
            if preflight_members is None or self.is_stopping():
                return None
            if self._notifier_setup is not None and not self.is_stopping():
                self._notifier_setup(self)
            if self.is_stopping():
                return None
            self._signal_requested = False
            self._notify_error = None
            epoch = uuid.uuid4()
            instance_id = self._instance_id = epoch.hex
            self._create_runtime(idle.store)
            try:
                birth, boot = lifecycle_paths._native_identity(os.getpid())
            except (OSError, ValueError, IndexError) as error:
                raise store_layout.LayoutFault('owner-identity-unavailable') from error
            owner = store_layout._IncumbentOwner(str(epoch), os.getpid(), birth, boot,
                                                 str(self.runtime_dir), self._notifier_mode)
            self._check_idle_members(idle, preflight_members)
            if startup_channel is not None:
                try:
                    verified_startup.recheck_before_arm()
                    if self.is_stopping():
                        return None
                    owner_start.witness_child_epoch(startup_channel, idle, owner, deadline=startup_deadline)
                    startup_channel.close()
                    self._check_idle_members(idle, preflight_members)
                    verified_startup.recheck_before_arm()
                except owner_start.StartupRefused as error:
                    raise store_layout.LayoutFault(error.reason) from error
            if self.is_stopping():
                return None
            self._early_admission_members = preflight_members
            self._owned_arm = self._guard.arm(idle, owner)
            if self.is_stopping():
                return None
            self._admission_unresolved = True
            self._early_admission_members = None
            if self.is_stopping():
                return None
            admission = self._guard.admit_start(self._owned_arm)
            if self.is_stopping():
                return None
            if admission.members != preflight_members:
                raise store_layout.LayoutFault('member-changed')
            self._guard._check_admitted_members(self._owned_arm, preflight_members)
            if self.is_stopping():
                return None
            if admission.state != 'clear':
                self._start_identity_proved = True
                self._early_admission_members = preflight_members
                if admission.state == 'store_held':
                    raise ServiceStartRefused('store_held')
                if self._foreground is None:
                    self.stop()
                return None
            writer = StoreWriter(self.store_root, runtime_instance_id=instance_id,
                                 hooks=self._writer_hooks)
            holder = (self._lock_fd, Path(self.store_root) / 'api-service.lock', self._lock_identity)
            writer.bind_service_owner(holder, self._foreground)
            writer.bind_store_arm(self._guard, self._owned_arm, self.is_stopping, preflight_members)
            self.writer = writer
            writer.start(mode='service',
                         before_joins=ingest.startup_callback(self.runtime_dir / 'lifecycle.log'),
                         before_project_join=ingest.project_start_callback(),
                         project_join=self._project_join)
            result = writer.wait_started()
            if self.is_stopping():
                return None
            if cause := next((cause for cause in result.causes
                              if cause in ('start_fault', 'catalogue_unopenable')), None):
                self._writer_start_refused = True
                raise ServiceStartRefused(cause) from result.port.error

            def identity(conn):
                with closing(conn.execute('SELECT store_id, kind FROM catalogue_identity WHERE id=1')) as cursor:
                    return cursor.fetchone()

            observed = result.port.read_catalogue(identity)
            if observed is None or observed[0] != idle.store:
                raise store_layout.LayoutFault('member-unproved')
            store_id, kind = observed
            self._start_identity_proved = True
            serving = result.state == 'serving'
            if serving and writer.read_declared(
                    store_steps.Declared(catalogue='read', ledgers={}),
                    lambda conns: any(stop.scope == 'store'
                                      for stop in store_layout.open_stops(conns['catalogue']))):
                if self._foreground is None:
                    self.stop()
                return None
            if self.is_stopping():
                return None
            if self.components is None:
                build = api_platform.build_platform()
            else:
                composition = api_compose.compose_components(self.components)
                build = api_platform.PlatformBuild(api_registry.compile_registry(
                    composition.definitions, composition.handlers, (errors.api_error_catalog(),)), composition)
            self.registry = build.registry
            delivery_store_id = result.port.store_id()
            context = TerminalRegistrationContext(result.port, self.clock, self.store_root,
                                                  self._dispatch, self._arm_lifecycle_stop,
                                                  delivery_store_id=delivery_store_id)
            with self._condition:
                if self.is_stopping():
                    return None
                delivery_state.install_state(delivery_store_id,
                                             delivery_state.DeliveryState(self.clock, self.is_open))
                self._delivery_store_id = delivery_store_id
            owner_ports = {owner: factory(context)
                           for owner, factory in build.composition.port_factories.items()}
            platform_port = owner_ports.get('platform')
            if isinstance(platform_port, api_platform.PlatformPort):
                owner_ports['platform'] = replace(platform_port, open_at=self._open_console_at)
            try:
                register_port_acts(owner_ports)
            except (TypeError, ValueError):
                raise ServiceStartRefused('start_fault') from None
            self._queue = (owner_ports.get('console')
                           if serving and self.bridge_port is not None else None)
            if self._queue is not None:
                self._queue.runtime.read_sessions = self._read_queue_sessions
            operations = set(self.registry.operations) - {'protocol.connect', 'protocol.schema'}
            self.operation_ports = {}
            for operation in operations:
                owner = build.composition.owners.get(operation)
                if owner is None:
                    raise ServiceStartRefused('port_unrouted')
                port = owner_ports.get(owner)
                if port is None:
                    raise ServiceStartRefused('port_missing')
                self.operation_ports[operation] = port
            if set(self.operation_ports) != operations:
                raise ServiceStartRefused('port_unrouted')
            if not self._start_supervisor(delivery_store_id, owner_ports, result.port):
                return None
            artifact = api_schema.export_schema(self.registry, '3.0')
            self.runtime = api_protocol.RuntimeContext(store_id, kind, instance_id, version.KIT_VERSION,
                                                       build_id, serving, {'3.0': artifact})
            self._schema_digest = artifact.digest
            self.socket_path = str(self.runtime_dir / 'api.sock')
            self.ready_path = str(self.runtime_dir / 'ready.json')
            self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._listener.bind(self.socket_path)
            self._runtime_files['api.sock'] = self._inode(Path(self.socket_path))
            self._listener.listen(MAX_CONNECTIONS)
            self._listener.settimeout(0.1)
            ready = {'format': 'adt-ready-v1', 'socket': self.socket_path, 'store_id': store_id,
                     'build_id': build_id, 'schema_digest': artifact.digest, 'pid': os.getpid(),
                     **asdict(lifecycle_paths.ReadyFields(result.state, result.causes))}
            if self.bridge_port is not None:
                ready['bridge_origin'] = self._start_bridge(instance_id, store_id, artifact, page_files)
            pending = self.runtime_dir / 'ready.pending'
            with open(pending, 'x', opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
                status = os.fstat(stream.fileno())
                self._runtime_files['ready.pending'] = (status.st_dev, status.st_ino)
                json.dump(ready, stream, separators=(',', ':'))
                stream.flush()
                os.fsync(stream.fileno())
            writer.verify_service_owner()
            if self.is_stopping():
                return None
            if self._foreground is not None and not self._foreground.claim_ready_publication():
                return None
            projects = ()
            if serving:
                try:
                    projects = result.port.read_catalogue(lambda conn: tuple(
                        route.project_id for route in store_layout.project_routes(conn)
                        if route.state == 'active'))
                except (WriterUnavailable, UndeclaredFile, sqlite3.Error, OSError,
                        store_layout.LayoutFault) as error:
                    if self.is_stopping():
                        return None
                    raise ServiceStartRefused('catalogue_unopenable') from error
                if self.is_stopping():
                    return None
                writer.prepare_startup_join(projects)
            if self.bridge_port is None:
                os.replace(pending, self.ready_path)
            else:
                try:
                    os.link(pending, self.ready_path, follow_symlinks=False)
                except FileExistsError:
                    raise ServiceStartRefused('runtime_dir_unsafe', runtime=str(self.runtime_dir)) from None
            self._runtime_files['ready.json'] = self._runtime_files['ready.pending']
            if self.bridge_port is not None:
                pending.unlink()
            self._runtime_files.pop('ready.pending')
            self._publish_locator()
            if self.is_stopping():
                return None
            if self._foreground is not None and not self._foreground.acknowledge_ready():
                return None
            self._install_signals()
            for project in projects:
                self._join_tickets[project] = writer.start_published_join(project)
            if (self._notifier_mode == 'configured' and self._queue is not None
                    and (self.queue_notifier is not None or self._notifier_custodian is not None)):
                with self._notify_lock:
                    if not self.is_stopping():
                        thread = threading.Thread(target=self._notify_queue, name='adt-queue-notify')
                        thread.start()
                        self._notify_thread = thread
            return self.ready_path
        except store_layout.LayoutFault:
            if self.is_stopping():
                return None
            self._start_refused_after_writer = self.writer is not None
            if self._foreground is None:
                self.stop()
            raise
        except WriterUnavailable as error:
            if self.is_stopping() and error.reason in ('stopped', 'closed'):
                return None
            raise
        except ServiceStartRefused as refusal:
            self._start_refused_after_writer = self.writer is not None
            if self._foreground is None:
                try:
                    self.stop()
                except BaseException as error:
                    refusal.add_note(f'Service stop after refusal failed: {error}')
            raise
        except BaseException:
            if self._foreground is None:
                self.stop()
            raise
        finally:
            if startup_channel is not None:
                startup_channel.close()

    def _start_supervisor(self, store_id, owner_ports, store):
        with self._stop_lock:
            if self.is_stopping():
                return False
            try:
                context = supervision.RowContext(self.operation_ports, None, self._notifier_mode,
                                                 store=store, queue=self._queue)
                outputs = tuple(supervision.ROW_BUILDERS[name](context)
                                for name, owner in _ALPHA_SUPERVISION_ROWS
                                if owner in owner_ports and name in supervision.ROW_BUILDERS)
                if any(row.queue is not None or row.alarm_argv is not None for row in outputs):
                    raise ValueError('alpha_supervision_has_queue_or_alarm')
                supervisor = supervision.Supervisor(
                    clock_ms=supervision.default_clock_ms, wall_ms=self.clock,
                    tick=threading.Event.wait, deliver=None, notifier=context.notifier,
                )
                self._supervisor = supervisor
                supervisor.start(outputs, owner_ports.keys())
                if not self.is_stopping():
                    supervision.install_view(store_id, supervisor)
                    self._supervision_store_id = store_id
            except Exception as error:
                raise ServiceStartRefused('start_fault') from error
            return not self.is_stopping()

    def _stop_supervisor(self, attempt):
        supervisor, self._supervisor = self._supervisor, None
        if supervisor is None:
            return
        try:
            supervisor.stop(attempt)
        finally:
            store_id, self._supervision_store_id = self._supervision_store_id, None
            if store_id is not None:
                supervision.remove_view(store_id)

    @staticmethod
    def _inode(path):
        try:
            status = path.lstat()
        except FileNotFoundError:
            return None
        return status.st_dev, status.st_ino

    @staticmethod
    def _runtime_folder(store_id):
        # Name the folder create_runtime_dir makes, without inspecting it, for the refusal's words.
        try:
            anchor, components = lifecycle_paths._runtime_base(
                platform=sys.platform, environ=os.environ, home=os.path.expanduser('~'))
            return str(anchor.joinpath(*components, lifecycle_paths.store_key(store_id)))
        except (OSError, UnicodeError, ValueError):
            return None

    # The members a serve publishes, as _verify_recovery_publications lists them.
    _RUNTIME_MEMBERS = frozenset({'api.sock', 'ready.json', 'ready.pending', 'open.html'})
    _READY_LIMIT = 65536

    @staticmethod
    def _lock_runtime(fd):
        """Hold the runtime folder for this engine's life; a second holder is refused, never waited for."""
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    @classmethod
    def _left_members_are_ours(cls, fd, members):
        for name in members:
            status = os.stat(name, dir_fd=fd, follow_symlinks=False)
            kind = stat.S_ISSOCK if name == 'api.sock' else stat.S_ISREG
            if not kind(status.st_mode) or status.st_uid != os.getuid():
                return False
        return True

    @classmethod
    def _left_ready_is_ours(cls, fd, store_id):
        try:
            ready = os.open('ready.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except FileNotFoundError:
            return True
        try:
            if not stat.S_ISREG(os.fstat(ready).st_mode):
                return False
            data = os.read(ready, cls._READY_LIMIT + 1)
        finally:
            os.close(ready)
        if len(data) > cls._READY_LIMIT:
            return False
        try:
            value = json.loads(data)
        except (ValueError, UnicodeError, RecursionError):
            return False
        return (isinstance(value, dict) and value.get('format') == 'adt-ready-v1'
                and value.get('store_id') == store_id)

    @staticmethod
    def _engine_answers(path):
        """True when a connect within 1 second succeeds; an error other than none-listening raises."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            try:
                probe.connect(str(path))
            except (FileNotFoundError, ConnectionRefusedError, TimeoutError):
                return False
        return True

    def _take_over_runtime(self, path, store_id):
        """Remove a runtime folder a lost engine of this store left, under the store's guard."""
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # A live engine holds this lock for its life, so the lock is the liveness test.
            self._lock_runtime(fd)
            status = os.fstat(fd)
            members = set(os.listdir(fd))
            if (not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid()
                    or stat.S_IMODE(status.st_mode) != 0o700 or not members <= self._RUNTIME_MEMBERS
                    or not self._left_members_are_ours(fd, members)
                    or not self._left_ready_is_ours(fd, store_id)):
                raise ValueError('unsafe_directory')
            if self._engine_answers(path / 'api.sock'):
                raise ValueError('engine_answers')
            for name in members:
                os.unlink(name, dir_fd=fd)
            os.rmdir(path)
        finally:
            os.close(fd)

    def _make_runtime(self, store_id):
        """Make the store's runtime folder, taking over one a lost engine left; answer the folder and whether."""
        create = functools.partial(lifecycle_paths.create_runtime_dir, store_id, platform=sys.platform,
                                   environ=os.environ, home=os.path.expanduser('~'))
        try:
            return create(), False
        except FileExistsError:
            path = Path(lifecycle_paths.socket_path(store_id, platform=sys.platform, environ=os.environ,
                                                    home=os.path.expanduser('~'))).parent
            self._take_over_runtime(path, store_id)
            return create(), True

    def _release_runtime_lock(self):
        fd, self._runtime_lock = self._runtime_lock, None
        if fd is not None:
            os.close(fd)

    def _create_runtime(self, store_id):
        try:
            self.runtime_dir, taken_over = self._make_runtime(store_id)
            fd = os.open(self.runtime_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            self._runtime_lock = fd
            self._lock_runtime(fd)
            status = os.fstat(fd)
            if (not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid()
                    or stat.S_IMODE(status.st_mode) != 0o700 or self._inode(self.runtime_dir) != (
                        status.st_dev, status.st_ino)):
                raise ValueError('unsafe_directory')
            self._runtime_inode = (status.st_dev, status.st_ino)
        except lifecycle_paths._UnsafeRuntimeFolder as error:
            self._release_runtime_lock()
            folder = self._runtime_folder(store_id)
            if folder is not None and str(error.path) != folder:
                raise ServiceStartRefused('runtime_dir_unsafe', base=str(error.path)) from None
            raise ServiceStartRefused('runtime_dir_unsafe', runtime=folder) from None
        except (OSError, ValueError, lifecycle_paths.HeldMetadataUnavailable):
            self._release_runtime_lock()
            raise ServiceStartRefused('runtime_dir_unsafe', runtime=self._runtime_folder(store_id)) from None
        if taken_over:
            try:
                strings.emit('stderr', 'serve-runtime-takeover', runtime=shown_path(str(self.runtime_dir)),
                             path=shown_path(self.store_root))
            except (OSError, ValueError) as error:
                strings.report_diagnostic(error)

    def _dispatch(self, state, request, *, principal=None):
        return api_protocol.dispatch_api(state, request, self.runtime,
                                         self.registry, self.operation_ports, principal=principal)

    def _page_dispatch(self, state, request, *, principal=None):
        if not self._admits():
            raise ConnectionError('bridge is stopping')
        return self._dispatch(state, request, principal=principal)

    def _arm_lifecycle_stop(self):
        # Called by the lifecycle handler only after confirming the durable Store stop.
        self._request_stop.committed = True

    def _finish_lifecycle_reply(self):
        # The same request thread reaches this boundary even if its peer is gone.
        if not getattr(self._request_stop, 'committed', False):
            return
        del self._request_stop.committed
        with self._lifecycle_stop_lock:
            if self._lifecycle_stop_started:
                return
            self._lifecycle_stop_started = True
        threading.Thread(target=self.stop, kwargs={'exit_status': 0},
                         name='engine-lifecycle-stop').start()

    def _open_console_at(self, item_id: str) -> str:
        bridge = self._bridge
        if bridge is None:
            raise OSError('launch_page_unavailable')
        return bridge.open_at(item_id)

    def _start_bridge(self, instance_id, store_id, artifact, page_files):
        from relay_engine import api_operator_bridge

        self._bridge = api_operator_bridge._new_operator_bridge(
            port=self.bridge_port, run_id=instance_id, store_id=store_id, clock_ms=self.clock,
            dispatch=self._page_dispatch, supervisor_post=None,
            open_backend=lambda: _DiscoveryConnection(self.socket_path), runtime_dir=self.runtime_dir,
            page_registry=self.registry, page_state=lambda: api_protocol.ConnectionState(
                'connected', None, artifact.protocol, artifact.digest),
            drain_seconds=BRIDGE_STOP_DRAIN, admission=self._admits,
            after_page_reply=self._finish_lifecycle_reply, page_files=page_files)
        return self._bridge.start()

    def _read_queue_sessions(self, projects):
        from relay_engine import api_delivery

        return api_delivery.open_session_states(self.writer, projects)

    def _queue_pass(self, projects):
        from relay_engine.operator_queue import host_notice

        queue = self._queue
        try:
            ingest.question_ingest_pass(queue.port, sorted(projects), self.clock())
            host_notice.host_notice_pass(queue.port, sorted(projects), self.clock(),
                                         queue.runtime.read_sessions,
                                         gone_since=queue.runtime.doorbell_gone_since)
            saga.reconcile_pass(queue.port, queue.runtime, self.clock, stopping=self.is_stopping)
        except records.JobUnavailable:
            queue.runtime.ready = False
            if not self.is_stopping():
                raise

    def _notify_queue(self):
        custody = self._notifier_custodian
        program, deliver = self.queue_notifier if custody is None else (custody.program, None)

        def send(argv):
            if self.is_stopping():
                raise notifier.DeliveryCancelled()
            deliver(argv)

        try:
            if custody is not None:
                deadline = custody.spawned_at + NOTIFIER_ACK_WINDOW_S
                if not custody.acknowledge(deadline, self.is_stopping):
                    return
            while not self.is_stopping():
                if custody is None:
                    notifier.notify_pass(self._queue.port, send, self.clock(), notifier=program)
                else:
                    notifier.notify_pass(self._queue.port, send, self.clock(), notifier=program,
                                         offer=custody.offer, settled=custody.settled,
                                         stopping=self.is_stopping)
                self._stopping.wait(QUEUE_INTERVAL)
        except Exception as error:
            self._notify_error = error

    def is_stopping(self):
        return (self._signal_requested or self._stopping.is_set()
                or (self._foreground is not None and self._foreground.admission_closed))

    def _signal(self, signum, frame):
        if self._installing_foreground_signals:
            if self._pending_foreground_signal is None:
                self._pending_foreground_signal = time.monotonic()
            return
        if self._foreground is not None:
            self._foreground._observed_signal(time.monotonic())
            return
        if self.bridge_port is not None:
            self._signal_requested = True
            return
        if not self._stop_lock.acquire(blocking=False):
            return
        try:
            self._stop_owned()
        finally:
            self._stop_lock.release()

    def serve_forever(self) -> None:
        with self._condition:
            if not self._admits() or self._acceptor_running:
                return
            self._acceptor_running = True
        try:
            self._serve_loop()
        finally:
            with self._condition:
                self._acceptor_running = False
                self._condition.notify_all()

    def _serve_loop(self):
        next_queue_pass = 0.0
        while self._admits():
            if self._notify_error is not None:
                if isinstance(self._notify_error, records.JobUnavailable):
                    self._queue.runtime.ready = False
                raise self._notify_error
            writer = self.writer
            if self._queue is not None and time.monotonic() >= next_queue_pass and writer is not None:
                if projects := writer.served_projects():
                    self._queue_pass(projects)
                    next_queue_pass = time.monotonic() + QUEUE_INTERVAL
            try:
                client, _ = self._listener.accept()
            except socket.timeout:
                continue
            except (OSError, AttributeError):
                if self.is_stopping():
                    break
                raise
            with self._condition:
                if not self._admits() or len(self._clients) >= MAX_CONNECTIONS:
                    client.close()
                    continue
                connection_id = uuid.uuid4().hex
                state = replace(api_protocol.initial_connection_state(), connection_id=connection_id)
                self._clients[client] = connection_id
                thread = threading.Thread(target=self._connection, args=(client, state))
                try:
                    thread.start()
                except BaseException:
                    client.close()
                    del self._clients[client]
                    raise
                self._threads.add(thread)

    def is_open(self, connection_id: str) -> bool:
        with self._condition:
            return connection_id in self._clients.values()

    def _retire_delivery_state_if_drained(self) -> None:
        # Caller holds the connection-table lock.
        if not self._clients and self._delivery_store_id is not None:
            delivery_state.remove_state(self._delivery_store_id)
            self._delivery_store_id = None

    @staticmethod
    def _exact(client, size):
        data = bytearray()
        while len(data) < size:
            part = client.recv(size - len(data))
            if not part:
                return None
            data.extend(part)
        return bytes(data)

    def _read_request(self, client, state):
        prefix = self._exact(client, 4)
        if prefix is None:
            return None
        size = int.from_bytes(prefix, 'big')
        budget = REQUEST_BUDGET_BOUND if state.binding is not None else REQUEST_BUDGET_UNBOUND
        if size == 0 or size > budget:
            return api_wire.ProtocolRefusal(None, 'malformed_frame', True)
        body = self._exact(client, size)
        return None if body is None else api_wire.decode_api_frame(body, self.registry)

    def _connection(self, client, state=None):
        state = api_protocol.initial_connection_state() if state is None else state
        try:
            while not self.is_stopping():
                request = self._read_request(client, state)
                if request is None or not self._admits():
                    break
                try:
                    answer = self._dispatch(state, request)
                    if answer.response is not None:
                        operation = request.op if isinstance(request, api_wire.ApiRequest) else None
                        context = None
                        if (operation == 'protocol.schema' and 'result' in answer.response):
                            context = api_registry.DiscoveryValidationContext('schema_reply',
                                answer.state.negotiated_protocol, answer.state.negotiated_schema_digest)
                        client.sendall(api_wire.encode_api_response(answer.response, self.registry, operation, context))
                finally:
                    self._finish_lifecycle_reply()
                state = answer.state
                if answer.close:
                    break
        except OSError:
            pass
        finally:
            client.close()
            with self._condition:
                self._clients.pop(client, None)
                self._threads.discard(threading.current_thread())
                if self.is_stopping():
                    self._retire_delivery_state_if_drained()
                self._condition.notify_all()

    def stop(self, *, exit_status: int | None = None) -> int | None:
        if self._foreground is not None:
            return self._stop_foreground(exit_status)
        with self._stop_lock:
            self._stop_owned()

    def _stop_foreground(self, exit_status):
        epoch = self._foreground
        attempt = epoch.enter_stop()
        if attempt is None:
            attempt = epoch.wait_for_attempt()
        report = None
        with self._stop_lock:
            if self._foreground is not epoch:
                return 0
            if not epoch.retiring:
                epoch.retiring = True
                writer = self.writer
                if self._writer_start_refused:
                    # The refusal is already reported by serve. This child
                    # never served a run, even if its writer settles cleanly.
                    exit_status = 75
                elif exit_status is None:
                    # Pre-writer stops keep landed retirement. An owner-started
                    # child with a writer retires back to its parent over the descriptor.
                    restart = (writer is not None and epoch._process_owner
                               and epoch._signal_observed and self._retirement_fd is None)
                    exit_status = 75 if restart else 0
                epoch._requested_exit_status = exit_status
                try:
                    receipt = self._stop_owned(attempt)
                except Exception as error:
                    report = time.monotonic(), error
                    if writer is None:
                        writer = self.writer
                    if (not self._start_refused_after_writer and writer is not None
                            and not epoch._writer_report_started
                            and epoch._writer_settle_returned and time.monotonic() < attempt.hard):
                        try:
                            self._write_lifecycle_stop_report(epoch, writer, attempt)
                        except Exception:
                            # Keep the original retirement failure for the landed diagnostic.
                            pass
                else:
                    if epoch.try_seal_clean(receipt):
                        self._restore_signals()
                        epoch.finish()
                        registry = _foreground_registry
                        with registry.lock:
                            self._signals_orphaned = bool(self._signals)
                            self._foreground = None
                            registry.discard(epoch)
                        if epoch._process_owner and exit_status:
                            raise SystemExit(exit_status)
                        return exit_status
                    report = time.monotonic(), None
        if report is not None and self._stop_report is not None and time.monotonic() < attempt.diagnostic:
            try:
                observed, error = report
                cause = type(error).__name__ if error is not None else 'clean-seal-lost'
                outstanding = str(error) if error is not None else cause
                # Preparing the diagnostic might consume its remaining budget.
                if time.monotonic() < attempt.diagnostic:
                    self._stop_report(self._instance_id, attempt.origin, epoch.holder,
                                      cause, observed - attempt.origin, outstanding)
            except Exception:
                pass
        # The original hard observer consumes an incomplete disposition.
        threading.Event().wait()

    def _write_lifecycle_stop_report(self, epoch, writer, attempt):
        # A returned settle already built the report. Read that cached result
        # even if its record write timed out at the diagnostic cutoff.
        epoch._writer_report_started = True
        report = writer.stop_report(attempt)
        path = report.record_path
        if path is None:
            path = 'none'
        elif not strings._is_show_absolute(path):
            raw = os.fsencode(path)
            path = strings.rejected_value(hashlib.sha256(raw).hexdigest()[:12], len(raw))
        status = 75 if epoch._settled_exit_status is None else epoch._settled_exit_status
        strings.emit('stderr', 'engine-service-stop', run_id=self._instance_id,
                     status=status, abandoned=len(report.abandoned), record_path=path)
        if report.record_error is not None:
            api_writer.emit_stop_record_lines(report.record)
        return report

    def _retire_before_writer(self, attempt, deadline):
        if self._seal_custody is not None:
            if not self._seal_custody.close(deadline):
                raise OSError('approval seal exclusion retirement incomplete')
            self._seal_custody = None
        acquired = (self._notify_lock.acquire() if deadline is None else
                    self._notify_lock.acquire(timeout=max(0, deadline - time.monotonic())))
        if not acquired:
            raise OSError('notifier retirement incomplete')
        try:
            notify_thread = self._notify_thread
        finally:
            self._notify_lock.release()

        if self._idle_fd is not None:
            fd, self._idle_fd = self._idle_fd, None
            os.close(fd)
        custody = self._notifier_custodian
        if custody is not None:
            custody.begin_stop(attempt)
        if self._listener is not None:
            self._listener.close()
            self._listener = None
        with self._condition:
            if deadline is not None:
                self._condition.wait_for(lambda: not self._acceptor_running,
                                         max(0, deadline - time.monotonic()))
                if self._acceptor_running:
                    raise OSError('service acceptor retirement incomplete')
            clients = tuple(self._clients)
            threads = tuple(self._threads)
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self.writer is not None:
            # Drain parked callers after Unix shutdown so they observe normal transport closure.
            self.writer.cancel_startup_join_wait()
        if self._bridge is not None:
            if not self._bridge.stop(deadline=deadline):
                raise OSError('operator transport retirement incomplete')
            self._bridge = None
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(None if deadline is None else max(0, deadline - time.monotonic()))
        with self._condition:
            if deadline is not None and (self._clients or self._threads):
                raise OSError('service transport retirement incomplete')
            self._retire_delivery_state_if_drained()
        if notify_thread is not None:
            notify_thread.join(None if deadline is None else max(0, deadline - time.monotonic()))
            if notify_thread.is_alive():
                raise OSError('notifier retirement incomplete')
            self._notify_thread = None
        if custody is not None:
            if not custody.retire(deadline):
                raise OSError('notifier custody unresolved')
            self._notifier_custodian = None
        if attempt is not None:
            epoch = self._foreground
            gate = epoch.notifier_gate
            if gate is not None and not gate.wait_released(deadline):
                raise OSError('notifier writer retirement incomplete')
            if not epoch.join_fencer(attempt):
                raise OSError('store fence incomplete')

    def _stop_owned(self, attempt=None):
        self._stopping.set()
        supervisor_attempt = attempt
        if self._supervisor is not None:
            if supervisor_attempt is None:
                supervisor_attempt = _StopAttempt(time.monotonic())
            self._supervisor.begin_stop()
        deadline = None if attempt is None else attempt.work
        try:
            self._retire_before_writer(attempt, deadline)
        except Exception:
            try:
                self._stop_supervisor(supervisor_attempt)
            except Exception:
                # Keep the original failure for the landed retirement diagnostic.
                pass
            raise
        self._stop_supervisor(supervisor_attempt)
        port = getattr(self, 'operation_ports', {}).get('relay.read')
        reads = getattr(port, 'reads', None)
        if isinstance(reads, RelayReadsService):
            note_deadline = deadline if deadline is not None else _StopAttempt(time.monotonic()).work
            reads.close(note_deadline)
        writer_settled = self.writer is None
        try:
            if attempt is not None:
                epoch = self._foreground
                if self.writer is not None:
                    settled = self.writer.settle_service_stop(attempt)
                    foreground_retiring = isinstance(epoch, _ForegroundEpoch) and epoch.retiring
                    if foreground_retiring:
                        epoch._writer_settle_returned = True
                    if settled is not True:
                        raise OSError('store retirement incomplete')
                    writer_settled = True
                    if foreground_retiring and not self._start_refused_after_writer:
                        # Settling the writer alone does not prove retirement of a
                        # refused start. The observer retains its default 75.
                        epoch._settled_exit_status = epoch._requested_exit_status
                        if time.monotonic() < attempt.hard:
                            report = self._write_lifecycle_stop_report(epoch, self.writer, attempt)
                            if report.abandoned and epoch._process_owner:
                                os._exit(epoch._requested_exit_status)
            elif self.writer is not None:
                if not self.writer.settle_private_io(None):
                    raise OSError('store retirement incomplete')
                writer_settled = True
            if deadline is not None and time.monotonic() >= deadline:
                raise OSError('retirement deadline reached')
            self.writer = None
            if self._start_identity_proved:
                self._admission_unresolved = False
            if self._locator_inode is not None:
                name = lifecycle_paths._LIVE_LOCATOR
                locator = Path(self.store_root) / name
                self._guard._check_lock()
                if self._inode(locator) != self._locator_inode:
                    raise OSError('live locator changed')
                os.unlink(name, dir_fd=self._guard._root_fd)
                self._locator_inode = None
            if self._runtime_inode is not None:
                self._withdraw_runtime()
            self._runtime_inode = self.runtime_dir = None
            self._release_runtime_lock()
            identity = None
            if self._guard is not None:
                self._guard._check_lock()
                identity = self._guard.lock_identity
                if self._owned_arm is not None and not self._admission_unresolved:
                    if self._checkpointing:
                        raise OSError('checkpoint epoch remains armed')
                    if self._early_admission_members is not None:
                        self._guard._check_admitted_members(self._owned_arm, self._early_admission_members)
                    proof = self._guard._retirement_proof(self._owned_arm, b'all original service I/O settled')
                    idle = self._guard.retire(self._owned_arm, proof)
                    self._retired_admission = idle, proof
                    self._early_admission_members = None
                    self._owned_arm = None
                    if self._retirement_fd is not None:
                        fd, self._retirement_fd = self._retirement_fd, None
                        _write_private_frame(fd, store_layout._encode_idle_receipt(idle, proof),
                                             deadline if deadline is not None else time.monotonic() + 2)
                self._guard._check_lock()
                self._guard.close()
                self._guard = None
                self._lock_fd = None
            if self._retirement_fd is not None:
                fd, self._retirement_fd = self._retirement_fd, None
                os.close(fd)
        finally:
            # Settle the writer first, then let Store retirement finish or raise.
            if writer_settled:
                self._stop_seal(deadline)
        if attempt is None:
            self._restore_signals()
            return None
        if self._owned_arm is not None:
            raise OSError('Store admission unresolved; original arm remains fenced')
        return _RetirementReceipt(attempt, identity)

    def _withdraw_runtime(self):
        runtime = self.runtime_dir
        with ExitStack() as stack:
            directory = lifecycle_paths._open_directory(stack, runtime)
            if (store_layout._inode(os.fstat(directory)) != self._runtime_inode
                    or self._inode(runtime) != self._runtime_inode):
                raise OSError('runtime directory changed')
            if set(os.listdir(directory)) != self._runtime_files.keys():
                raise OSError('runtime publications unresolved')

            def identity(name):
                return store_layout._inode(os.stat(name, dir_fd=directory, follow_symlinks=False))

            if any(identity(name) != expected for name, expected in self._runtime_files.items()):
                raise OSError('runtime publication changed')
            for name in ('ready.json', 'api.sock', 'ready.pending'):
                if name not in self._runtime_files:
                    continue
                if identity(name) != self._runtime_files[name]:
                    raise OSError('runtime publication changed')
                os.unlink(name, dir_fd=directory)
                del self._runtime_files[name]
            if self._inode(runtime) != self._runtime_inode:
                raise OSError('runtime directory changed')
            runtime.rmdir()
