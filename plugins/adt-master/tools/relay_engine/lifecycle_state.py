"""Closed lifecycle observations, ordinary status values, and held discovery."""
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import re
from shlex import quote
import sqlite3
import time
from typing import TYPE_CHECKING, Literal

from relay_engine import strings
from relay_engine.lifecycle_lock import HolderRecord

if TYPE_CHECKING:
    from relay_engine.store_layout import ProjectRoute

DownReason = Literal['ordinary', 'identity_unavailable', 'restore_blocked', 'unavailable']
_CAUSES = ('store_job_open', 'catalogue_unopenable', 'catalogue_faulted', 'start_fault', 'ingest_fault')
_STATES = ('running', 'stopped', 'down', 'not answering', 'busy')
_DOWN_REASONS = ('ordinary', 'identity_unavailable', 'restore_blocked', 'unavailable')
_HEX32 = re.compile(r'[0-9a-f]{32}\Z')
_HEX64 = re.compile(r'[0-9a-f]{64}\Z')


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _text(value):
    return type(value) is str


def _optional_text(value):
    return value is None or _text(value)


def _pid(value):
    return type(value) is int and 1 <= value <= 2**64 - 1


def _texts(value):
    return type(value) is tuple and all(_text(member) for member in value)


@dataclass(frozen=True, slots=True)
class ProjectLine:
    project_id: str
    name: str
    state: Literal['served', 'stopped', 'not_served_yet']
    stopped_since: str | None

    def __post_init__(self):
        _require(_text(self.project_id) and _text(self.name) and _text(self.state)
                 and self.state in ('served', 'stopped', 'not_served_yet')
                 and _optional_text(self.stopped_since), 'invalid_project_line')


@dataclass(frozen=True, slots=True)
class RestoreNotChecked:
    kind: Literal['not_checked'] = 'not_checked'

    def __post_init__(self):
        _require(_text(self.kind) and self.kind == 'not_checked', 'invalid_restore_not_checked')


@dataclass(frozen=True, slots=True)
class RestoreClear:
    kind: Literal['clear'] = 'clear'

    def __post_init__(self):
        _require(_text(self.kind) and self.kind == 'clear', 'invalid_restore_clear')


@dataclass(frozen=True, slots=True)
class RestoreUnfinished:
    recovery_job_id: str
    backup: str
    kind: Literal['unfinished'] = field(default='unfinished', kw_only=True)

    def __post_init__(self):
        _require(_text(self.kind) and self.kind == 'unfinished'
                 and _text(self.recovery_job_id) and _text(self.backup), 'invalid_restore_unfinished')


@dataclass(frozen=True, slots=True)
class RestoreAmbiguousObservation:
    job_ids: tuple[str, ...]
    kind: Literal['ambiguous'] = field(default='ambiguous', kw_only=True)

    def __post_init__(self):
        _require(_text(self.kind) and self.kind == 'ambiguous'
                 and _texts(self.job_ids), 'invalid_restore_ambiguous')


@dataclass(frozen=True, slots=True)
class RestoreCheckFailed:
    exception_type: str
    kind: Literal['check_failed'] = field(default='check_failed', kw_only=True)

    def __post_init__(self):
        _require(_text(self.kind) and self.kind == 'check_failed'
                 and _text(self.exception_type), 'invalid_restore_check_failed')


RestoreObservation = (RestoreNotChecked | RestoreClear | RestoreUnfinished
                      | RestoreAmbiguousObservation | RestoreCheckFailed)
_RESTORE_TYPES = (RestoreNotChecked, RestoreClear, RestoreUnfinished,
                  RestoreAmbiguousObservation, RestoreCheckFailed)


def _restore(value):
    _require(type(value) in _RESTORE_TYPES, 'invalid_restore_observation')
    value.__post_init__()


@dataclass(frozen=True, slots=True)
class EngineState:
    state: Literal['running', 'stopped', 'down', 'not answering', 'busy']
    build_id: str | None
    pid: int | None
    store_state: str | None
    held_causes: tuple[str, ...]
    stopped_since: str | None
    holder: HolderRecord | None
    projects: tuple[ProjectLine, ...]
    workers: tuple[Mapping, ...]
    lines: tuple[str, ...]
    stopped_by: str | None
    mode: Literal['normal']
    normal_ready_path: str | None
    down_reason: DownReason | None
    restore_observation: RestoreObservation
    offline_routes: 'tuple[ProjectRoute, ...] | None' = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        _require(_text(self.state) and self.state in _STATES
                 and _text(self.mode) and self.mode == 'normal', 'invalid_normal_state')
        _require(_optional_text(self.build_id) and (self.pid is None or _pid(self.pid))
                 and _optional_text(self.store_state) and _optional_text(self.stopped_since)
                 and _optional_text(self.stopped_by) and _optional_text(self.normal_ready_path)
                 and _texts(self.lines), 'invalid_normal_member')
        _require(self.down_reason is None or (_text(self.down_reason)
                 and self.down_reason in _DOWN_REASONS), 'invalid_down_reason')
        _require(self.state == 'down' or self.down_reason is None, 'down_reason_outside_down')
        _require(_texts(self.held_causes)
                 and all(cause in _CAUSES for cause in self.held_causes)
                 and tuple(cause for cause in _CAUSES if cause in self.held_causes) == self.held_causes,
                 'invalid_held_causes')
        _require(self.store_state in (None, 'serving', 'held'), 'invalid_store_state')
        _require((self.store_state == 'held') == bool(self.held_causes), 'contradictory_store_state')
        _require(type(self.projects) is tuple
                 and all(type(project) is ProjectLine for project in self.projects), 'invalid_projects')
        for project in self.projects:
            project.__post_init__()
        _require(type(self.workers) is tuple
                 and all(isinstance(worker, Mapping) for worker in self.workers), 'invalid_workers')
        _require(self.holder is None or type(self.holder) is HolderRecord, 'invalid_holder')
        if self.holder is not None:
            self.holder.__post_init__()
        _restore(self.restore_observation)
        # Required wire fields cannot turn into fabricated text or null values.
        if self.state == 'running':
            _require(_pid(self.pid), 'missing_answering_pid')
        if self.state == 'not answering':
            _require((self.pid is None) == (self.normal_ready_path is None),
                     'unpaired_not_answering_identity')
        if self.state == 'stopped':
            _require(_text(self.stopped_since) and _text(self.stopped_by), 'missing_stop_text')


@dataclass(frozen=True, slots=True)
class HeldDiagnosticObservation:
    runtime_instance_id: str
    verified_build_id: str
    verified_schema_digest: str
    held_causes: tuple[str, ...]
    kind: Literal['held_diagnostic'] = field(default='held_diagnostic', kw_only=True)
    provenance: Literal['correlated_error_probe'] = field(default='correlated_error_probe', kw_only=True)

    def __post_init__(self):
        _require(_text(self.kind) and self.kind == 'held_diagnostic'
                 and _text(self.provenance) and self.provenance == 'correlated_error_probe',
                 'invalid_diagnostic_provenance')
        _require(_text(self.runtime_instance_id) and _HEX32.fullmatch(self.runtime_instance_id)
                 and _text(self.verified_build_id) and _HEX64.fullmatch(self.verified_build_id)
                 and _text(self.verified_schema_digest) and _HEX64.fullmatch(self.verified_schema_digest)
                 and type(self.held_causes) is tuple
                 and self.held_causes == ('catalogue_unopenable',), 'invalid_diagnostic_metadata')


@dataclass(frozen=True, slots=True)
class HeldProbeOutcome:
    kind: Literal['absent', 'stale_safe', 'verified', 'invalid_unavailable', 'timed_out']
    diagnostic: HeldDiagnosticObservation | None = None

    def __post_init__(self):
        _require(_text(self.kind) and self.kind in (
            'absent', 'stale_safe', 'verified', 'invalid_unavailable', 'timed_out'),
            'invalid_held_probe_kind')
        if self.kind == 'verified':
            _require(type(self.diagnostic) is HeldDiagnosticObservation, 'missing_verified_diagnostic')
            self.diagnostic.__post_init__()
        else:
            _require(self.diagnostic is None, 'unexpected_held_diagnostic')


@dataclass(frozen=True, slots=True)
class DiagnosticEngineState:
    diagnostic: HeldDiagnosticObservation
    pid: int
    lines: tuple[str, ...]
    restore_observation: RestoreNotChecked
    mode: Literal['held_diagnostic'] = field(default='held_diagnostic', kw_only=True)
    state: Literal['running'] = field(default='running', kw_only=True)
    store_id: None = field(default=None, kw_only=True)
    store_kind: None = field(default=None, kw_only=True)
    projects: None = field(default=None, kw_only=True)
    workers: None = field(default=None, kw_only=True)
    build_id: None = field(default=None, kw_only=True)
    normal_ready_path: None = field(default=None, kw_only=True)
    down_reason: None = field(default=None, kw_only=True)
    stopped_at: None = field(default=None, kw_only=True)
    stopped_by: None = field(default=None, kw_only=True)

    def __post_init__(self):
        _require(_text(self.mode) and self.mode == 'held_diagnostic'
                 and _text(self.state) and self.state == 'running'
                 and type(self.diagnostic) is HeldDiagnosticObservation
                 and _pid(self.pid) and _texts(self.lines), 'invalid_diagnostic_state')
        self.diagnostic.__post_init__()
        _require(all(value is None for value in (self.store_id, self.store_kind, self.projects,
                 self.workers, self.build_id, self.normal_ready_path, self.down_reason,
                 self.stopped_at, self.stopped_by)), 'diagnostic_normal_metadata')
        _require(type(self.restore_observation) is RestoreNotChecked, 'diagnostic_restore_checked')
        self.restore_observation.__post_init__()


EngineObservation = EngineState | DiagnosticEngineState


def state_json(state: EngineState) -> dict:
    """Serialize supplied ordinary data; diagnostics have no ordinary value."""
    if type(state) is not EngineState:
        raise TypeError('ordinary_engine_state_required')
    # Recheck the boundary rather than coerce malformed or unknown records.
    state.__post_init__()
    running = state.state == 'running'
    stopped = state.state == 'stopped'
    holder = None
    if state.state == 'busy':
        record = state.holder
        holder = ({'kind': 'unnamed', 'name': None, 'pid': None} if record is None else
                  {'kind': 'engine' if record.holder == 'engine' else 'command',
                   'name': record.holder, 'pid': str(record.pid)})
    return {
        'state': 'not_answering' if state.state == 'not answering' else state.state,
        'pid': str(state.pid) if state.pid is not None and
        state.state in ('running', 'not answering') else None,
        'held_causes': list(state.held_causes) if running and state.store_state == 'held' else [],
        'stopped_at': state.stopped_since if stopped else None,
        'stopped_by': state.stopped_by if stopped else None,
        'holder': holder,
        'projects': [{'project_id': project.project_id, 'name': project.name,
                      'state': project.state, 'stopped_since': project.stopped_since}
                     for project in state.projects] if running else [],
    }


def diagnostic_state_json(state: DiagnosticEngineState) -> dict:
    if type(state) is not DiagnosticEngineState:
        raise TypeError('diagnostic_engine_state_required')
    state.__post_init__()
    diagnostic = state.diagnostic
    return {
        'format': 'adt-engine-diagnostic-status-v1',
        'state': 'running',
        'mode': 'held_diagnostic',
        'pid': str(state.pid),
        'runtime_instance_id': diagnostic.runtime_instance_id,
        'build_id': diagnostic.verified_build_id,
        'schema_digest': diagnostic.verified_schema_digest,
        'held_causes': list(diagnostic.held_causes),
        'projects': None,
        'workers': None,
        'stopped_at': None,
        'stopped_by': None,
    }


def probe_held_diagnostic(root: str, *, deadline: float | None = None) -> HeldProbeOutcome:
    """Verify one held discovery reply on the socket derived for the selected root."""
    return _probe_held_diagnostic(root, deadline=deadline)


def _probe_held_diagnostic(root, *, deadline=None, socket_budget=None, verified_pid=None):
    from relay_engine.lifecycle_paths import HeldMetadataUnavailable, read_held_locator

    invalid = HeldProbeOutcome('invalid_unavailable')
    try:
        locator = read_held_locator(root)
    except (HeldMetadataUnavailable, OSError, ValueError, RuntimeError):
        return invalid
    if locator is None:
        return HeldProbeOutcome('absent')

    from errno import ECONNREFUSED, ENOENT
    from secrets import randbelow
    import socket
    from time import monotonic

    from relay_engine import api_definitions, api_platform, api_registry, api_schema, api_wire, jcs, version

    try:
        build = version.fingerprint(Path(__file__).resolve().parents[1])
        if locator.build_id != build:
            return invalid
        registry = api_platform.build_platform().registry
        schema = api_schema.export_schema(registry, '3.0')
    except (version.FingerprintError, OSError, ValueError):
        return invalid
    if locator.schema_digest != schema.digest:
        return invalid

    instance = locator.paths.runtime_instance_id
    request_id = str(1 + randbelow(api_definitions.MAX_UINT64))
    request = jcs.jcs_encode({
        'request_id': request_id,
        'op': 'protocol.connect',
        'args': {
            'supported': {'min': schema.protocol, 'max': schema.protocol},
            'required_build_id': build, 'required_schema_digest': schema.digest,
        },
    })
    expected_error = {
        'code': 'E_API_UNAVAILABLE',
        'class': 'unavailable',
        'cause': {
            'kind': 'held_identity_unavailable', 'runtime_instance_id': instance,
            'build_id': build, 'schema_digest': schema.digest,
        },
        'remedy': 'inspect_held_store',
    }
    socket_deadline = monotonic() + 1.0 if socket_budget is None else socket_budget()
    if deadline is not None:
        socket_deadline = min(socket_deadline, deadline)

    def remaining():
        seconds = socket_deadline - monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    decoder = api_wire.ApiFrameDecoder()
    try:
        remaining()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(remaining())
            try:
                connection.connect(locator.paths.socket_path)
            except OSError as error:
                if error.errno in (ENOENT, ECONNREFUSED):
                    return HeldProbeOutcome('stale_safe')
                raise
            connection.settimeout(remaining())
            connection.sendall(len(request).to_bytes(4, 'big') + request)
            while True:
                connection.settimeout(remaining())
                fragment = connection.recv(4096)
                remaining()
                if not fragment:
                    return invalid
                frames = decoder.feed(fragment)
                if frames:
                    break
            if len(frames) != 1:
                return invalid
            decoder.finish()
            response = api_wire.strict_json_loads(frames[0])
            if response != {'request_id': request_id, 'error': expected_error}:
                return invalid
            error = api_registry.validate_type(registry, api_definitions.TypeRef('ApiError'),
                                               response['error'])
            if isinstance(error, api_registry.ValidationFailure):
                return invalid

            # Only a valid held reply needs confirmation that the peer closed cleanly.
            connection.settimeout(remaining())
            trailing = connection.recv(1)
            remaining()
            if trailing:
                return invalid
    except TimeoutError:
        return HeldProbeOutcome('timed_out')
    except (OSError, api_wire.ApiFrameError, api_wire.StrictJsonError):
        return invalid

    if verified_pid is not None:
        verified_pid(locator.pid)
    return HeldProbeOutcome('verified', HeldDiagnosticObservation(
        instance, build, schema.digest, locator.held_causes))


ProbeOutcome = Literal['answered', 'refused', 'timeout']


@dataclass(frozen=True, slots=True)
class ProbeResult:
    outcome: ProbeOutcome
    status: Mapping | None
    build_id: str | None


def _running_fields(status, pid):
    """Decode only the established seven-key running status contract."""
    if (not isinstance(status, Mapping)
            or set(status) != {'state', 'pid', 'held_causes', 'stopped_at', 'stopped_by', 'holder', 'projects'}
            or status['state'] != 'running' or status['pid'] != str(pid)
            or any(status[key] is not None for key in ('stopped_at', 'stopped_by', 'holder'))
            or type(status['held_causes']) is not list or type(status['projects']) is not list):
        raise ValueError('invalid_running_status')
    causes = tuple(status['held_causes'])
    if causes != tuple(cause for cause in _CAUSES if cause in causes):
        raise ValueError('invalid_held_causes')
    return causes, tuple(ProjectLine(**row) for row in status['projects'])


def probe_ready_status(ready, *, deadline: float) -> ProbeResult:
    """Read normal status over one connection without using the ready build as the answer."""
    from errno import ECONNREFUSED, ENOENT
    import socket
    from relay_engine import api_definitions, api_platform, api_registry, api_wire, jcs

    refused = ProbeResult('refused', None, None)
    timeout = ProbeResult('timeout', None, None)
    registry = api_platform.build_platform().registry
    connected = False

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    def request(connection, request_id, op, args):
        decoder = api_wire.ApiFrameDecoder()
        frame = jcs.jcs_encode({'request_id': request_id, 'op': op, 'args': args})
        connection.settimeout(remaining())
        connection.sendall(len(frame).to_bytes(4, 'big') + frame)
        while True:
            connection.settimeout(remaining())
            chunk = connection.recv(65536)
            remaining()
            if not chunk:
                raise ValueError('missing_status_reply')
            frames = decoder.feed(chunk)
            if frames:
                break
        if len(frames) != 1:
            raise ValueError('ambiguous_status_reply')
        decoder.finish()
        envelope = api_wire.strict_json_loads(frames[0])
        if (type(envelope) is not dict or envelope.get('request_id') != request_id
                or set(envelope) not in ({'request_id', 'result'}, {'request_id', 'error'})):
            raise ValueError('invalid_status_reply')
        return envelope.get('result')

    try:
        remaining()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(remaining())
            connection.connect(ready.socket)
            connected = True
            answer = request(connection, '1', 'protocol.connect', {
                'supported': {'min': '3.0', 'max': '3.0'},
                'required_schema_digest': ready.schema_digest,
            })
            valid = api_registry.validate_type(registry, api_definitions.TypeRef('ConnectResult'), answer)
            if (isinstance(valid, api_registry.ValidationFailure) or answer['protocol'] != '3.0'
                    or answer['schema_digest'] != ready.schema_digest
                    or answer['store_id'] != ready.store_id):
                return refused
            status = request(connection, '2', 'engine.status', {})
            _running_fields(status, ready.pid)
            return ProbeResult('answered', status, answer['build_id'])
    except TimeoutError:
        return timeout
    except OSError as error:
        return refused if connected or error.errno in (ENOENT, ECONNREFUSED) else timeout
    except (ValueError, TypeError, api_wire.ApiFrameError, api_wire.StrictJsonError):
        return refused


def _ordinary(state, line, *, pid=None, path=None, build=None, store=None, causes=(),
              holder=None, projects=(), since=None, by=None, why=None, restore=None):
    return EngineState(state, build, pid, store, causes, since, holder, projects, (), (line,),
                       by, 'normal', path, why, RestoreNotChecked() if restore is None else restore)


def _busy(record, path):
    if record is None:
        line = ("The store is in use by a process the kit cannot name, so the engine's state cannot "
                "be read now. Run adt engine status again in a few seconds.")
    elif record.holder == 'engine':
        line = (f'The engine is starting (process {record.pid}) and has not answered yet. '
                'Run adt engine status again in a minute.')
    else:
        line = (f"The store is in use by {record.holder} (process {record.pid}), so the engine's "
                "state cannot be read until it finishes. Run adt engine status again when it has finished.")
    return _ordinary('busy', line, holder=record, path=path)


def _unavailable(*, path=None, why='unavailable', restore=None, line=None):
    if line is None:
        line = 'The engine is down and its state could not be established. Run adt engine status again.'
    return _ordinary('down', line, path=path, why=why, restore=restore)


def _identity_line(root, fault):
    from relay_engine import lifecycle_paths

    return fault.line if isinstance(fault, lifecycle_paths.StoreUnreadable) else lifecycle_paths.identity_line(root, fault)


UNPRINTABLE_STORE_HINT = ("This store's folder name holds characters this terminal cannot show exactly, "
                          "so no command is shown; give its folder to --store-root yourself.")


def lifecycle_command(root, act, *, project=None):
    from relay_engine import owner_start

    command = {'start': 'adt engine start', 'stop': 'adt engine stop'}[act]
    if project is not None:
        command += f' --project {quote(project)}'
    if Path(root) != owner_start._production_root():
        command += f' --store-root {quote(str(root))}'
    return command if strings.terminal_field(command) == command else None


def store_start_command(root):
    return lifecycle_command(root, 'start')


def stopped_store_lines(root, since):
    line = f'The engine is stopped since {since}.'
    command = store_start_command(root)
    return ((line, UNPRINTABLE_STORE_HINT) if command is None else
            (f'{line} Start it with: {command}',))


def cold_start_lines(root, routes, project_id=None):
    from relay_engine import owner_start

    if Path(root) != owner_start._production_root():
        return ("This alpha has no command that starts an engine for a store outside your home's .adt folder.",)
    active = {route.project_id: route.name for route in routes if route.state == 'active'}
    startable = owner_start.startable_projects(root, tuple(active))
    if startable is None:
        return ("The engine's store is in use, so this command cannot tell which project can start it; "
                'run it again in a moment.',)
    if not startable:
        return ('No active project in this store has a restart record that adt engine run '
                'can use, so it cannot start this store in this alpha.',)
    prefix = ()
    choices = ()
    if project_id not in startable:
        if project_id is not None:
            name = active.get(project_id, project_id)
            prefix = (f'Project {name} has no restart record yet, so the start uses another project.',)
        if len(startable) == 1:
            project_id = startable[0]
        else:
            project_id = 'PROJECT_ID'
            choices = ('Projects that can start: ' + ', '.join(
                f'{active[item]} ({item})' for item in startable),)
    command = f'adt engine run --store-root {quote(str(root))} --project-id {quote(project_id)}'
    if strings.terminal_field(command) != command:
        return (UNPRINTABLE_STORE_HINT,)
    return (*prefix, f'To start it in this terminal: {command}', *choices)


def _read_offline_status(root):
    from uuid import uuid4
    from relay_engine import api_writer, store_layout, store_steps
    writer = api_writer.StoreWriter(root, runtime_instance_id=uuid4().hex)
    try:
        writer.start()
        def read(conns):
            db = conns['catalogue']
            return store_layout.open_stops(db), store_layout.project_routes(db)

        return writer.read_declared(store_steps.Declared(catalogue='read', ledgers={}), read)
    finally:
        if not writer.settle_private_io(time.monotonic() + 2.0):
            os._exit(75)


def _locked_observation(root, path, identity_ok, identity_fault):
    from relay_engine import api_writer, errors, store_backup, store_layout

    try:
        unfinished = store_backup.unfinished_restore(root)
    except store_backup.RestoreAmbiguous as error:
        return _unavailable(path=path, why='restore_blocked',
                            restore=RestoreAmbiguousObservation(error.job_ids),
                            line=(f'Restores of store {root} (jobs {", ".join(error.job_ids)}) '
                                  'stopped while replacing the store. Run this command again.'))
    except Exception as error:
        return _unavailable(
            path=path, why='restore_blocked', restore=RestoreCheckFailed(type(error).__name__),
            line=(f'The engine store at {root} could not be checked for an unfinished restore '
                  f'({type(error).__name__}: {error}). Run this command again; if this line repeats, '
                  'the store needs the operator.'))
    if unfinished is not None:
        return _unavailable(path=path, why='restore_blocked',
                            restore=RestoreUnfinished(unfinished.recovery_job_id, unfinished.backup),
                            line=(f'A restore of store {root} from {unfinished.backup} (job '
                                  f'{unfinished.recovery_job_id}) stopped while replacing the store. '
                                  f'Run adt store restore {quote(unfinished.backup)} --store-root '
                                  f'{quote(root)} to finish it, then run this command again.'))
    clear = RestoreClear()
    if not identity_ok:
        return _unavailable(path=path, why='identity_unavailable', restore=clear,
                            line=_identity_line(root, identity_fault) if identity_fault is not None else None)
    try:
        rows, routes = _read_offline_status(root)
    except (api_writer.WriterUnavailable, api_writer.UndeclaredFile, store_layout.LayoutFault,
            sqlite3.DatabaseError, errors.EngineError, OSError) as error:
        return _unavailable(path=path, why='identity_unavailable', restore=clear,
                            line=_identity_line(root, error.__cause__ or error))
    row = next((row for row in rows if row.scope == 'store'), None)
    if row is not None:
        since = row.stopped_at
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00', since):
            since = since[:-6] + 'Z'
        lines = stopped_store_lines(root, since)
        stopped = _ordinary('stopped', lines[0], path=path, since=since, by=row.stopped_by, restore=clear)
        return replace(stopped, lines=lines)
    observation = _ordinary('down', 'The engine is not running.', path=path, why='ordinary', restore=clear)
    return replace(observation, offline_routes=tuple(routes))


def engine_state(store_root: str, *, probe, lock, clock, deadline=None) -> EngineObservation:
    """Observe the root in held, ready, then lock/restore order.

    Socket deadlines, including a caller's cap, are absolute monotonic times.
    The observer's clock seam does not set or spend the transport budget.
    """
    from relay_engine import api_client, errors, lifecycle_paths, store_cli, store_layout

    root = lifecycle_paths.canonical_locator_root(store_root)
    socket_limit = None
    verified_pid = None

    def socket_deadline():
        nonlocal socket_limit
        if socket_limit is None:
            socket_limit = time.monotonic() + 1.0
            if deadline is not None:
                socket_limit = min(socket_limit, deadline)
        return socket_limit

    def record_verified_pid(pid):
        nonlocal verified_pid
        verified_pid = pid

    held = _probe_held_diagnostic(root, socket_budget=socket_deadline, verified_pid=record_verified_pid)
    if held.kind == 'verified':
        return DiagnosticEngineState(held.diagnostic, verified_pid, (
            'The engine is held because the catalogue could not be opened.',
            'Normal store identity, projects, workers and engine version are unavailable.',
        ), RestoreNotChecked())
    if held.kind not in ('absent', 'stale_safe'):
        return _ordinary('not answering', 'The engine for the held store is not answering.')

    def observe(*, lookup, retry_pointer=False):
        path = None
        identity_ok = False
        identity_fault = None
        if lookup:
            try:
                target = lifecycle_paths.store_target(root)
            except (lifecycle_paths.StoreUnreadable, errors.EngineError) as error:
                identity_fault = error
            except (ValueError, OSError):
                return _unavailable()
            else:
                identity_ok = True
                store_id, path = target.store_id, target.ready_path
                try:
                    ready = api_client.read_ready_file(path)
                except api_client.LocalRefusal:
                    pass
                else:
                    if ready.store_id == store_id and _pid(ready.pid):
                        return _observe_ready(ready, path, probe, socket_deadline())

        try:
            with lock(root, 'adt engine status'):
                return _locked_observation(root, path, identity_ok, identity_fault)
        except store_cli.StoreBusy as busy:
            if retry_pointer:
                try:
                    disappeared = lifecycle_paths.read_held_locator(root) is None
                except (lifecycle_paths.HeldMetadataUnavailable, OSError, ValueError, RuntimeError):
                    disappeared = False
                if disappeared:
                    return observe(lookup=True)
            return _busy(busy.record, path)
        except (store_layout.LayoutFault, OSError):
            return _unavailable(path=path, why='identity_unavailable' if identity_fault is not None else 'unavailable',
                                line=_identity_line(root, identity_fault) if identity_fault is not None else None)

    return observe(lookup=held.kind == 'absent', retry_pointer=held.kind == 'stale_safe')


def _observe_ready(ready, path, probe, deadline):
    result = (probe(ready, deadline=deadline) if time.monotonic() < deadline
              else ProbeResult('timeout', None, None))
    if result.outcome == 'timeout':
        return _ordinary('not answering', f'The engine (process {ready.pid}) is not answering.',
                         pid=ready.pid, path=path)
    if result.outcome != 'answered' or not _text(result.build_id) or not _HEX64.fullmatch(result.build_id):
        return _unavailable(path=path)
    try:
        causes, projects = _running_fields(result.status, ready.pid)
    except (TypeError, ValueError):
        return _unavailable(path=path)
    line = f'The engine is running (process {ready.pid}).'
    if causes:
        line += f' The store is held: {", ".join(causes)}.'
    return _ordinary('running', line, pid=ready.pid, path=path, build=result.build_id,
                     store='held' if causes else 'serving', causes=causes, projects=projects)
