"""Terminal command for ending a project's restore hold."""
from relay_engine import api_client, lifecycle_paths, operator_terminal, store_layout, strings
from relay_engine.adt_cli import CommandGroup
from relay_engine.api_authority import RELEASE_PURPOSE, UNRESOLVED_RESERVATION
from relay_engine.seal_types import require_canonical_id


def _open_client():
    target = lifecycle_paths.console_target(str(store_layout.production_root()))
    if isinstance(target, lifecycle_paths.ConsoleTargetUnavailable):
        raise api_client.EndpointUnavailable('not_performed')
    return api_client.ApiClient.open(api_client.read_ready_file(target.ready_path))


def authority_group(confirm, *, open_client=_open_client):
    def run(args):
        try:
            project = require_canonical_id(args.project)
        except ValueError:
            strings.emit('stderr', 'authority-end-hold-project-id')
            return 2
        try:
            client = open_client()
        except (api_client.EndpointUnavailable, api_client.LocalRefusal):
            strings.emit('stderr', 'authority-end-hold-engine-unavailable')
            return 75
        try:
            result = confirm(client, RELEASE_PURPOSE, {'project_id': project},
                             act_line=strings.render('authority-end-hold-act-line', project=project))
        except operator_terminal.ActNotSent:
            strings.emit('stderr', 'authority-end-hold-not-sent')
            return 1
        except operator_terminal.ActAnswerLost:
            strings.emit('stderr', 'authority-end-hold-answer-lost')
            return 1
        finally:
            client.close()
        if isinstance(result, api_client.ApiErrorValue):
            if (result.code == 'E_API_ADMISSION' and result.cause.get('kind') == 'policy'
                    and result.cause.get('engine_code') == UNRESOLVED_RESERVATION):
                strings.emit('stderr', 'authority-end-hold-reservation-unresolved', project=project)
            else:
                strings.emit('stderr', 'authority-end-hold-refused', code=result.code, cause=result.cause['kind'])
            return 1
        if result == {'outcome': 'not-held'}:
            strings.emit('stdout', 'authority-end-hold-not-held', project=project)
            return 1
        if result == {'outcome': 'ended'}:
            strings.emit('stdout', 'authority-end-hold-ended', project=project)
            strings.emit('stdout', 'authority-end-hold-next')
            return 0
        strings.emit('stderr', 'authority-end-hold-unreadable')
        return 1

    def build(commands):
        authority = commands.add_parser('authority')
        nested = authority.add_subparsers(dest='authority_command', required=True)
        end_hold = nested.add_parser('end-hold')
        end_hold.add_argument('project', metavar='PROJECT')
        end_hold.set_defaults(handler=run)

    return CommandGroup('authority', build)
