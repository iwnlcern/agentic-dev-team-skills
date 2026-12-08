"""Terminal engine lifecycle commands and read-only status rendering."""
from collections.abc import Callable
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import re
from shlex import quote
import sqlite3
import time
from uuid import UUID, uuid4

from relay_engine import api_client, api_lifecycle, api_writer, errors, lifecycle_lock, lifecycle_paths
from relay_engine import lifecycle_state as state, operator_terminal, store_backup, store_cli, store_layout, store_steps, strings

_STAMP = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|\+00:00)')
_HELD_LINES = {'ingest_fault': "The engine's startup ingest failed.",
               'catalogue_faulted': "The engine's catalogue faulted."}


def printed_stop_time(text, *, now=None, to_local=datetime.astimezone, form='dated'):
    """Print the stop instant in the zone at that instant, not the current offset."""
    if _STAMP.fullmatch(text) is None:
        return text
    try:
        instant = datetime.fromisoformat(text.removesuffix('Z') + '+00:00'
                                         if text.endswith('Z') else text)
        local = to_local(instant)
    except (ValueError, OverflowError, OSError):
        return text
    if form == 'today' and now is not None and local.date() == now.date():
        return local.strftime('%H:%M today')
    return local.strftime('%Y-%m-%d %H:%M')


def _line(text):
    strings.emit('stdout', 'engine-status-line', line=strings.terminal_field(text))


def _status_exit(observation):
    if observation.state in ('running', 'stopped'):
        return 0
    # Only a failed held-diagnostic probe produces not answering without a pid.
    # A pathless unavailable down comes from local setup/read, not the normal probe.
    if observation.state == 'not answering' and observation.pid is None:
        return 1
    if observation.state == 'down' and (
            observation.down_reason == 'identity_unavailable'
            or (observation.down_reason == 'unavailable' and observation.normal_ready_path is None)):
        return 1
    return 75


def _stopped_lines(instant, root):
    return state.stopped_store_lines(root, printed_stop_time(instant))


def _status_lines(observation, root):
    if type(observation) is state.DiagnosticEngineState:
        yield from observation.lines
        yield (f'Verified build {observation.diagnostic.verified_build_id}; '
               f'schema {observation.diagnostic.verified_schema_digest}.')
        return
    if observation.state == 'stopped':
        yield from _stopped_lines(observation.stopped_since, root)
    else:
        yield from observation.lines
        if observation.offline_routes is not None:
            yield from state.cold_start_lines(root, observation.offline_routes)
    if observation.state == 'running' and observation.store_state == 'held':
        stop = state.lifecycle_command(root, 'stop')
        start = state.store_start_command(root)
        omitted = stop is None or start is None
        restart = '' if omitted else f' Run {stop}, then {start}; if this line repeats, the store needs the operator.'
        for cause in observation.held_causes:
            yield _HELD_LINES.get(cause, f'The engine store is held ({cause}).') + restart
        if omitted:
            yield state.UNPRINTABLE_STORE_HINT
        return
    if observation.state != 'running':
        return
    omitted = False
    for project in observation.projects:
        if project.state == 'served':
            yield f'Project {project.name} is served.'
        elif project.state == 'not_served_yet':
            yield f'Project {project.name} is not served yet; the engine is still starting it.'
        else:
            since = printed_stop_time(project.stopped_since)
            command = state.lifecycle_command(root, 'start', project=project.name)
            line = f'Project {project.name} is stopped since {since}.'
            if command is None:
                yield line
                omitted = True
            else:
                yield f'{line} Start it with: {command}'
    if omitted:
        yield state.UNPRINTABLE_STORE_HINT


def _stop_record_blocks(root):
    from relay_engine import api_writer

    try:
        for record in api_writer.read_stop_records(root):
            yield api_writer.stop_record_lines(record)
    except Exception as error:
        yield error


def run_status(store_root=None, *, as_json=False):
    from relay_engine import lifecycle_paths, store_cli, store_layout

    selected = str(store_layout.production_root()) if store_root is None else store_root
    try:
        root = lifecycle_paths.canonical_locator_root(selected)
    except (FileNotFoundError, NotADirectoryError):
        _line(f'No engine store at {selected}.')
        return 1
    except ValueError as error:
        _line(f'The engine store at {selected} could not be read ({type(error).__name__}). Run this command again.')
        return 1
    observation = state.engine_state(root, probe=state.probe_ready_status,
                                     lock=store_cli.held_store, clock=time.monotonic)
    try:
        if type(observation) not in (state.EngineState, state.DiagnosticEngineState):
            raise ValueError('unknown engine observation')
        observation.__post_init__()
    except ValueError:
        _line('The engine state could not be established. Run adt engine status again.')
        return 1
    if as_json:
        value = (state.diagnostic_state_json(observation) if type(observation) is state.DiagnosticEngineState
                 else state.state_json(observation))
        strings.emit('stdout', 'engine-status-json', result=strings.ordered_status_json(value))
    else:
        for line in _status_lines(observation, root):
            _line(line)
        for block in _stop_record_blocks(root):
            if isinstance(block, Exception):
                _line(f'The stop records could not be shown ({type(block).__name__}).')
                break
            strings.emit('stdout', 'engine-status-gap')
            _line('An earlier stop left work unfinished:')
            for line in block:
                strings.emit('stdout', 'engine-status-store-record-line', line=line)
    return _status_exit(observation)


def _act_lines(*lines):
    for line in lines:
        strings.emit('stdout', 'engine-lifecycle-line', line=strings.terminal_field(line))


def _guard_lines(root):
    try:
        unfinished = store_backup.unfinished_restore(root)
    except store_backup.RestoreAmbiguous as error:
        return (f'Two restores of store {root} (jobs {", ".join(error.job_ids)}) stopped while replacing '
                'the store, so the engine does not start. Run adt store restore with either backup; '
                'it names both.')
    except Exception as error:
        return (f'The engine store at {root} could not be checked for an unfinished restore '
                f'({type(error).__name__}: {error}), so the engine does not start. Run this command '
                'again; if this line repeats, the store needs the operator.')
    if unfinished is not None:
        return (f'A restore of store {root} from {unfinished.backup} (job {unfinished.recovery_job_id}) '
                f'stopped while replacing the store, so the engine does not start. Run adt store restore '
                f'{quote(unfinished.backup)} to finish it, then run this command again.')
    return None


def _project_snapshot(db, argument):
    if argument is None:
        return None, tuple(store_layout.project_routes(db))
    try:
        by_id = str(UUID(argument)) == argument
    except ValueError:
        by_id = False
    try:
        route = store_layout.route(db, **({'project_id': argument} if by_id else {'name': argument}))
    except store_layout.RouteUnavailable:
        route = None
    return route, tuple(store_layout.project_routes(db))


def _read_snapshot(db, argument):
    route, routes = _project_snapshot(db, argument)
    rows = store_layout.open_stops(db)
    store_stop = next((row for row in rows if row.scope == 'store'), None)
    row = (store_stop if argument is None else
           next((row for row in rows if route is not None
                 and row.scope == 'project' and row.project_id == route.project_id), None))
    return route, routes, row, store_stop


def _snapshot(root, argument):
    with closing(store_layout.open_catalogue_readonly(root)) as db:
        db.execute('BEGIN').close()
        return _read_snapshot(db, argument)


def _offline_snapshot(root, argument, kind, run_id):
    with store_backup.jobs_lock(root):
        writer = api_writer.StoreWriter(root, kind=kind, runtime_instance_id=run_id)
        try:
            writer.start()
            return writer.read_declared(store_steps.Declared('read', {}),
                                        lambda conns: _read_snapshot(conns['catalogue'], argument))
        finally:
            try:
                settled = writer.settle_private_io(time.monotonic() + 2.0)
            except BaseException:
                settled = False
            if not settled:
                api_writer._command_exit_unsettled(
                    "The engine could not confirm the store's files are closed.", _act_lines)


def _past(act):
    return 'stopped' if act == 'stop' else 'started'


def _unknown_project(act, root, argument, routes):
    pending = next((item for item in routes
                    if item.state == 'creating' and argument in (item.name, item.project_id)), None)
    if pending is None:
        _act_lines(f'No project named {argument} in store {root}. Nothing changed.',
                   'Projects in this store: ' + ', '.join(item.name for item in routes if item.state == 'active'))
    else:
        _act_lines(f'Not {_past(act)}: project {pending.name} is still being created. Nothing changed.',
                   'Run this command again when it has been created.')
    return 1


def _project_start_hint(root, name, prefix):
    command = state.lifecycle_command(root, 'start', project=name)
    return state.UNPRINTABLE_STORE_HINT if command is None else f'{prefix}: {command}'


def _already_stopped(root, name, row):
    if name is None:
        return _stopped_lines(row.stopped_at, root)
    since = printed_stop_time(row.stopped_at, now=datetime.now().astimezone(), form='today')
    return (f'Project {name} is already stopped, since {since}. Nothing changed.',
            _project_start_hint(root, name, 'To start it again'))


def _answer_lines(root, act, name, answer, row=None):
    subject = 'the engine' if name is None else f'project {name}'
    title = 'The engine' if name is None else f'Project {name}'
    retry = 'Run this command again.'
    status = f"adt engine status shows {subject}'s state."
    if answer in ('stopped', 'stopping'):
        if name is None:
            return (f'The engine is {answer}.',)
        return (f'{title} is stopped.',
                "The engine now refuses every request from its agents, so none can send a relay, "
                "get an approval, or make a commit or merge that needs the engine's permission, "
                "until you start it again.",
                "Agents already running are not ended, and what they do without the engine still "
                "works, such as editing files, pushing to branches the kit does not protect, and "
                "opening pull requests.",
                'The other projects in this store keep running.',
                _project_start_hint(root, name, 'To start it again'))
    if answer == 'already_stopped':
        if row is not None:
            return _already_stopped(root, name, row)
        return (f'{title} is already stopped.', _project_start_hint(root, name, 'Start it with'))
    if answer == 'not_recorded':
        return ('Not stopped: the engine could not record the stop. Nothing changed.', retry)
    if answer == 'started':
        return (f'{title} is started.',)
    if answer == 'not_stopped':
        return (f'{title} is not stopped. Nothing changed.',) if name is not None else ()
    if answer == 'started_not_served':
        return (f'{title} is started, but the engine could not confirm its start notice, so it is not served yet.',
                retry)
    if answer == 'still_stopped':
        return (f'Not started: {subject} is still stopped. Nothing changed.', retry)
    if answer == 'not_known':
        first = f'The {act} was sent, but the engine could not yet confirm that it was recorded.'
        if act == 'start':
            return first, status
        detail = ('The engine reads the record at its next start.' if name is None else
                  f'Until it is confirmed, project {name} is not served; the engine reads the record at its next start.')
        return first, detail, status
    raise ValueError('unknown lifecycle answer')


def _confirm_local(purpose, args, *, store_id, act_line, prove):
    from relay_engine.operator_terminal import require_operator

    return require_operator(purpose, args, store_id=store_id, act_line=act_line,
                            prove=None if prove is None else lambda message: prove(message, act_line),
                            show=lambda line: strings.emit(
                                'stderr', 'engine-lifecycle-line', line=strings.terminal_field(line)))


def _tty_prove(prove):
    if prove is None:
        return None
    try:
        fd = os.open('/dev/tty', os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return None
    os.close(fd)
    return prove


def _act_line(act, route, root):
    from relay_engine.operator_check_words import render_act_line

    target = 'the engine' if route is None else f'project {route.name} ({route.project_id})'
    return render_act_line(f'{act.capitalize()} {target} in store {root}')


def _password_refusal(act, error):
    guide = 'See "Running the engine" in the kit\'s README.'
    install = 'To install it (one admin password): adt operator install-check'
    reinstall = 'To install it again (one admin password): adt operator install-check'
    reason, hint = {
        'prove_failed': ('your password was not confirmed.', None),
        'passwordless': ("sudo on this computer does not ask for a password for the kit's check, "
                         'so the kit cannot tell that it is you asking.', guide),
        'not_installed': ("the kit's password check is not installed on this computer.", install),
        'no_prove': ('this command can only be confirmed from a terminal where you can type your password.',
                     'Run it yourself in a terminal window.'),
        'not_permitted': ("your account is not allowed to run the kit's password check with sudo.", guide),
        'interpreter_unsafe': ("the Python that the kit's password check runs can be changed by an "
                               'account other than root, so the check cannot be trusted.', guide),
        'key_unsafe': ("the kit's password check key, /opt/adt-operator/operator-check.pub, can be changed "
                       'by an account other than root, so the check cannot be trusted.', reinstall),
        'bad_signature': ("the kit's password check answered with something that is not its signature, "
                          'so the kit cannot trust it.', reinstall),
        'timeout': ('the password check did not finish within 2 minutes.', None),
    }.get(error.reason, ('your password was not confirmed.', None))
    _act_lines(f'Not {_past(act)}: {reason} Nothing changed.', *((hint,) if hint else ()))
    return 1


def _cancelled(act):
    _act_lines(f'Not {_past(act)}: you cancelled. Nothing changed.')
    return 130


def _outcome(root, act, name, answer, row=None):
    _act_lines(*_answer_lines(root, act, name, answer, row))
    return 0 if answer in ('started', 'stopped', 'stopping') else 75 if answer == 'not_known' else 1


def _jobs_refusal(error):
    if isinstance(error, store_backup.JobsBusy):
        _act_lines('Another job is starting; try again.')
    else:
        _act_lines(f"The store's job lock could not be taken ({error.errno_name}). Nothing changed.")
    return 1


def _catalogue_unavailable(act):
    _act_lines(f"Not {_past(act)}: the store's machine database could not be opened. Nothing changed.",
               'See "Running the engine" in the kit\'s README.')
    return 1


@dataclass(frozen=True)
class _ColdStart:
    manager_store_id: str | None
    project_id: str | None
    routes: tuple[store_layout.ProjectRoute, ...]


def _offline_act(act, root, argument, prove, mark_write_possible):
    try:
        refused = _guard_lines(root)
        if refused is not None:
            _act_lines(refused)
            return 1, None
        kind = 'production' if Path(root) == store_layout.production_root().resolve() else 'isolated'
        run_id = uuid4().hex
        store_id = lifecycle_paths.store_target(root).store_id
    except (lifecycle_paths.StoreUnreadable, lifecycle_paths.UnsupportedLifecyclePlatform) as error:
        _act_lines(error.line)
        return 1, None
    except lifecycle_paths.RuntimeFolderUnavailable as error:
        _act_lines(*error.lines)
        return 1, None
    except (ValueError, OSError, errors.EngineError) as error:
        _act_lines(lifecycle_paths.identity_line(root, error))
        return 1, None
    try:
        route, routes, row, store_stop = _offline_snapshot(root, argument, kind, run_id)
    except (store_backup.JobsBusy, store_backup.JobsLockError) as error:
        return _jobs_refusal(error), None
    except (OSError, sqlite3.Error, store_layout.LayoutFault, errors.EngineError,
            api_writer.WriterUnavailable, api_writer.UndeclaredFile):
        return _catalogue_unavailable(act), None
    if argument is not None and route is None:
        return _unknown_project(act, root, argument, routes), None
    name, project_id = (None, None) if route is None else (route.name, route.project_id)
    if act == 'stop' and row is not None:
        return _outcome(root, act, name, 'already_stopped', row), None
    if act == 'start' and row is None:
        if route is not None and store_stop is not None:
            _act_lines(*_stopped_lines(store_stop.stopped_at, root))
            return 1, None
        return 0, _ColdStart(store_id if route is None else None, project_id, routes)
    scope, purpose = ('store', f'engine_{act}') if route is None else ('project', f'project_{act}')
    args = {} if route is None else {'project_id': project_id}
    try:
        principal = _confirm_local(purpose, args, store_id=store_id,
                                   act_line=_act_line(act, route, root), prove=_tty_prove(prove))
    except operator_terminal.OperatorCheckRefused as error:
        return _password_refusal(act, error), None
    if type(principal) is not operator_terminal.OperatorPrincipal or principal.surface != 'terminal':
        return _password_refusal(act, operator_terminal.OperatorCheckRefused('invalid_principal')), None
    try:
        mark_write_possible()
        answer = api_writer.record_lifecycle_act(
            root, kind=kind, runtime_instance_id=run_id, act=act, scope=scope, project_id=project_id,
            by=api_lifecycle.make_by(purpose, principal.surface),
            emit_answer=lambda value: _act_lines(*_answer_lines(root, act, name, value, row)))
    except (store_backup.JobsBusy, store_backup.JobsLockError) as error:
        return _jobs_refusal(error), None
    except (OSError, sqlite3.Error, api_writer.WriterUnavailable, store_layout.LayoutFault):
        return _catalogue_unavailable(act), None
    code = _outcome(root, act, name, answer, row)
    if act == 'start' and answer in ('started', 'not_stopped'):
        if route is not None and store_stop is not None:
            _act_lines(*_stopped_lines(store_stop.stopped_at, root))
            return 1, None
        return code, _ColdStart(store_id if route is None else None, project_id, routes)
    return code, None


def _live_act(act, root, argument, prove, confirm_live, deadline, mark_write_possible):
    try:
        target = lifecycle_paths.store_target(root)
        store_id = target.store_id
        ready = api_client.read_ready_file(target.ready_path)
        if ready.store_id != store_id:
            return None
        client = api_client.ApiClient.open(ready, deadline=deadline)
    except (lifecycle_paths.DamagedStoreIdentity, lifecycle_paths.UnsupportedLifecyclePlatform) as error:
        _act_lines(error.line)
        return 1
    except lifecycle_paths.RuntimeFolderUnavailable as error:
        _act_lines(*error.lines)
        return 1
    except (api_client.LocalRefusal, api_client.EndpointUnavailable, lifecycle_paths.StoreUnreadable, errors.EngineError,
            OSError, sqlite3.Error, store_layout.LayoutFault, ValueError):
        return None
    with closing(client):
        # A successful discovery identifies the Store before any password prompt.
        if act == 'start' and argument is None:
            _act_lines('The engine is running. Nothing changed.')
            return 0
        try:
            route, routes, row, _ = _snapshot(root, argument)
        except (OSError, sqlite3.Error, store_layout.LayoutFault, errors.EngineError):
            return _catalogue_unavailable(act)
        if argument is not None and route is None:
            return _unknown_project(act, root, argument, routes)
        name = None if route is None else route.name
        if act == 'stop' and row is not None:
            return _outcome(root, act, name, 'already_stopped', row)
        if act == 'start' and route is not None and row is None:
            return _outcome(root, act, name, 'not_stopped')
        proof = _tty_prove(prove)
        if confirm_live is None:
            return _password_refusal(act, operator_terminal.OperatorCheckRefused('no_prove'))
        purpose = f'engine_{act}' if route is None else f'project_{act}'
        args = {} if route is None else {'project_id': route.project_id}
        try:
            def checked_proof(message, line):
                if proof is None:
                    raise operator_terminal.OperatorCheckRefused('no_prove')
                signature = proof(message, line)
                mark_write_possible()
                return signature

            # Let the caller render typed local password failures.
            result = confirm_live(client, purpose, args, act_line=_act_line(act, route, root),
                                  prove=checked_proof, typed_refusals=True)
        except operator_terminal.OperatorCheckRefused as error:
            return _password_refusal(act, error)
        except operator_terminal.ActNotSent as error:
            if error.line is None:
                return _cancelled(act)
            _act_lines(error.line)
            return 1
        except operator_terminal.ActAnswerLost as error:
            subject = 'the engine' if name is None else 'the project'
            _act_lines(error.line, f"adt engine status shows {subject}'s state.")
            return 75
        if isinstance(result, api_client.ApiErrorValue):
            if result.cause.get('kind') == 'project_unknown':
                return _unknown_project(act, root, argument, routes)
            if result.code in ('E_TERMINAL_CHALLENGE', 'E_TERMINAL_CHECK', 'E_TERMINAL_INVALID'):
                _act_lines(f'Not {_past(act)}: the engine refused this terminal confirmation. Nothing changed.',
                           'Run this command again.')
                return 1
            kind = result.cause.get('kind')
            _act_lines(f'{result.code} {kind}' if kind else result.code)
            return 75 if result.code == 'E_API_UNAVAILABLE' else 1
        answer = result.get('result')
        if route is None:
            allowed = ('stopping',)
        else:
            from relay_engine.api_definitions import ENGINE_PROJECT_START_RESULTS, ENGINE_PROJECT_STOP_RESULTS

            allowed = ENGINE_PROJECT_STOP_RESULTS if act == 'stop' else ENGINE_PROJECT_START_RESULTS
        if answer not in allowed:
            return _outcome(root, act, name, 'not_known')
        if answer == 'already_stopped':
            try:
                _, _, row, _ = _snapshot(root, argument)
            except (OSError, sqlite3.Error, store_layout.LayoutFault, errors.EngineError):
                pass
        return _outcome(root, act, name, answer, row)


def _wait_exhausted(act, initial, last):
    holder = lifecycle_lock.same_live_holder(initial, last)
    if holder is None:
        _act_lines(f'Not {_past(act)}: the engine did not answer and something still holds the store. Nothing changed.',
                   "The kit cannot tell which process holds the store; adt engine status shows the engine's process.")
    elif holder.holder == 'engine':
        _act_lines(f'Not {_past(act)}: the engine did not answer and still holds the store. Nothing changed.',
                   f"End the engine's process with: kill {holder.pid}", 'then run this command again at once.')
    else:
        extra = store_backup.kill_line(holder.holder, holder.pid)
        _act_lines(f'Not {_past(act)}: {holder.holder} (process {holder.pid}) has held the store for 60 seconds. '
                   'Nothing changed.', 'Run this command again when it has finished.',
                   *((extra,) if extra is not None else ()))
    return 1


@dataclass(frozen=True)
class CommandIO:
    """Injected terminal and service-manager operations for lifecycle commands."""

    prove: Callable | None = None
    confirm_live: Callable | None = None
    manager_start: Callable[[str], bool] | None = None


def run_act(act, store_root, project, *, io: CommandIO):
    # An interrupt cannot establish that a request did not reach its destination.
    write_possible = False

    def mark_write_possible():
        nonlocal write_possible
        write_possible = True

    try:
        return _run_act(act, store_root, project, io, mark_write_possible)
    except KeyboardInterrupt:
        if not write_possible:
            return _cancelled(act)
        subject = 'the engine' if project is None else 'the project'
        _act_lines('Cancelled, but the request may already have been sent.',
                   f"adt engine status shows {subject}'s state.")
        return 130


def _run_act(act, store_root, project, io, mark_write_possible):
    selected = str(store_layout.production_root()) if store_root is None else store_root
    try:
        root = lifecycle_paths.canonical_locator_root(selected)
    except (FileNotFoundError, NotADirectoryError):
        _act_lines(f'No engine store at {selected}.')
        return 1
    except (OSError, ValueError) as error:
        _act_lines(state._identity_line(selected, error))
        return 1
    began = time.monotonic()
    deadline = began + 60
    waited = False
    first = True
    initial = None
    while True:
        with ExitStack() as hold:
            try:
                hold.enter_context(store_cli.held_store(root, f'adt engine {act}'))
            except store_cli.StoreBusy as busy:
                last = busy.record
            except (OSError, store_layout.LayoutFault) as error:
                _act_lines(state._identity_line(root, error))
                return 1
            else:
                code, cold_start = _offline_act(act, root, project, io.prove, mark_write_possible)
                break
        if first:
            initial = last
            first = False
            if project is not None:
                # Resolve before polling a busy holder. The no-service path above
                # instead applies the restore guard under the acquired lock.
                try:
                    route, routes, row, _ = _snapshot(root, project)
                except (OSError, sqlite3.Error, store_layout.LayoutFault, errors.EngineError):
                    # A command can own the lock without an open catalogue. Keep
                    # waiting rather than interpreting an unavailable read as absence.
                    pass
                else:
                    if route is None:
                        return _unknown_project(act, root, project, routes)
                    if act == 'stop' and row is not None:
                        return _outcome(root, act, route.name, 'already_stopped', row)
        now = time.monotonic()
        if now >= deadline:
            return _wait_exhausted(act, initial, last)
        if not waited and now >= began + 1:
            _act_lines('Waiting for the engine (up to 60 seconds)...')
            waited = True
        live = _live_act(act, root, project, io.prove, io.confirm_live,
                         min(deadline, now + 0.25), mark_write_possible)
        if live is not None:
            return live
        time.sleep(max(0, min(deadline, now + 0.25) - time.monotonic()))
    if cold_start is not None:
        if cold_start.manager_store_id is not None and io.manager_start is not None:
            mark_write_possible()
            if io.manager_start(cold_start.manager_store_id):
                return code
        _act_lines('The engine is not running.',
                   *state.cold_start_lines(root, cold_start.routes, cold_start.project_id))
        return code or 1
    return code
