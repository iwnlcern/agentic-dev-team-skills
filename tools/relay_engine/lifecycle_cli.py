"""The read-only engine status command over an observed lifecycle state."""
from datetime import datetime
import re
from shlex import quote
import time

from relay_engine import lifecycle_state as state, strings

_STAMP = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|\+00:00)')
_HELD_LINES = {'ingest_fault': "The engine's startup ingest failed.",
               'catalogue_faulted': "The engine's catalogue faulted."}
_HELD_EXIT = (' Run adt engine stop, then adt engine start; if this line repeats, '
              'the store needs the operator.')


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


def _status_lines(observation):
    if type(observation) is state.DiagnosticEngineState:
        yield from observation.lines
        yield (f'Verified build {observation.diagnostic.verified_build_id}; '
               f'schema {observation.diagnostic.verified_schema_digest}.')
        return
    if observation.state == 'stopped':
        since = printed_stop_time(observation.stopped_since)
        yield f'The engine is stopped since {since}. Start it with: adt engine start'
    else:
        yield from observation.lines
    if observation.state == 'running' and observation.store_state == 'held':
        for cause in observation.held_causes:
            yield _HELD_LINES.get(cause, f'The engine store is held ({cause}).') + _HELD_EXIT
        return
    if observation.state != 'running':
        return
    for project in observation.projects:
        if project.state == 'served':
            yield f'Project {project.name} is served.'
        elif project.state == 'not_served_yet':
            yield f'Project {project.name} is not served yet; the engine is still starting it.'
        else:
            since = printed_stop_time(project.stopped_since)
            yield (f'Project {project.name} is stopped since {since}. '
                   f'Start it with: adt engine start --project {quote(project.name)}')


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
        for line in _status_lines(observation):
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
