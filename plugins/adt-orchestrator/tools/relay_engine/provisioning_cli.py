"""Terminal clients for the local provisioning operations."""
from argparse import ArgumentParser
from collections.abc import Mapping
import os
import time

from relay_engine import api_client, lifecycle_paths, operator_terminal, store_layout, strings
from relay_engine.adt_cli import _refusal, _resolve
from relay_engine.submit import new_uuid7


def _issue_args(parser):
    parser.add_argument('seat_address')
    parser.add_argument('--skill', required=True)
    parser.add_argument('--boot', required=True, dest='boot_relay_id')
    parser.add_argument('--key')
    parser.add_argument('--session-id')
    parser.add_argument('--ready')


def _issue(args, resolver, *, operation='seat.issue'):
    key_id = new_uuid7(time.time_ns() // 1000000)
    try:
        key_path, session, ready = _resolve(args, resolver)
        key = api_client.read_key_file(key_path)
        client = api_client.ApiClient.open(api_client.read_ready_file(ready))
        try:
            resumed = client.call('session.resume', {'key_id': key.key_id,
                                  'key_secret': key.key_secret, 'session_id': session})
            if isinstance(resumed, api_client.ApiErrorValue):
                return _refusal(resumed)
            result = client.call(operation, {
                'seat_address': args.seat_address, 'skill': args.skill,
                'boot_relay_id': args.boot_relay_id, 'key_id': key_id,
            })
        finally:
            client.close()
    except (api_client.LocalRefusal, api_client.EndpointUnavailable) as error:
        strings.emit('stderr', 'adt-local-refusal', result=strings.machine_result({'local': str(error)}))
        return 1
    if isinstance(result, api_client.ApiErrorValue):
        return _refusal(result)
    strings.emit('stdout', 'reference-line', line=result['seat_address'] + ' ' + result['boot_path'])
    return 0


def run_seat_issue(argv: list[str]) -> int:
    parser = ArgumentParser(prog='adt seat issue')
    _issue_args(parser)
    return _issue(parser.parse_args(argv), None)


def run_seat_replace(argv: list[str]) -> int:
    parser = ArgumentParser(prog='adt seat replace')
    _issue_args(parser)
    return _issue(parser.parse_args(argv), None, operation='seat.replace')


def _claim_args(parser):
    parser.add_argument('role')
    parser.add_argument('--project', required=True)
    parser.add_argument('--team', required=True)
    parser.add_argument('--parent')
    parser.add_argument('--ready')


def _claim(args, resolver):
    ready = args.ready if args.ready is not None else os.environ.get('ADT_READY_FILE')
    if ready is None and resolver is not None:
        window = resolver()
        if window is not None:
            ready = window.ready_path
    request = {'role': args.role, 'project': args.project, 'team': args.team,
               'key_id': new_uuid7(time.time_ns() // 1000000)}
    if args.parent is not None:
        request['parent'] = args.parent
    try:
        client = api_client.ApiClient.open(api_client.read_ready_file(ready))
        try:
            result = client.call('seat.claim', request)
        finally:
            client.close()
    except (api_client.LocalRefusal, api_client.EndpointUnavailable) as error:
        strings.emit('stderr', 'adt-local-refusal', result=strings.machine_result({'local': str(error)}))
        return 1
    if isinstance(result, api_client.ApiErrorValue):
        return _refusal(result)
    strings.emit('stdout', 'reference-line', line=result['seat_address'] + ' ' + result['key_path'])
    return 0


def run_seat_claim(argv: list[str]) -> int:
    parser = ArgumentParser(prog='adt seat claim')
    _claim_args(parser)
    return _claim(parser.parse_args(argv), None)


def _replace_top(args, confirm):
    def local_refusal(reason):
        strings.emit('stderr', 'adt-local-refusal', result=strings.machine_result({'local': reason}))
        return 1

    if confirm is None:
        return local_refusal('operator_check_unavailable')
    request = {'seat_address': args.seat_address, 'key_id': new_uuid7(time.time_ns() // 1000000)}
    ready = args.ready if args.ready is not None else os.environ.get('ADT_READY_FILE')
    try:
        if ready is None:
            target = lifecycle_paths.console_target(str(store_layout.production_root()))
            if isinstance(target, lifecycle_paths.ConsoleTargetUnavailable):
                return local_refusal('endpoint_not_selected')
            ready = target.ready_path
        client = api_client.ApiClient.open(api_client.read_ready_file(ready))
        try:
            result = confirm(client, 'seat_replace_top', request,
                             act_line='Replace the top-seat key for ' + args.seat_address)
        finally:
            client.close()
    except (api_client.LocalRefusal, api_client.EndpointUnavailable) as error:
        return local_refusal(str(error))
    except operator_terminal.ActNotSent:
        return local_refusal('operator_check_not_sent')
    except operator_terminal.ActAnswerLost:
        return local_refusal('operator_check_answer_lost')
    if isinstance(result, api_client.ApiErrorValue):
        return _refusal(result)
    if (not isinstance(result, Mapping) or set(result) != {'seat_address', 'key_path'}
            or not all(type(value) is str for value in result.values())):
        return local_refusal('operator_check_invalid_answer')
    strings.emit('stdout', 'reference-line', line=result['seat_address'] + ' ' + result['key_path'])
    return 0


def _replace_top_args(parser):
    parser.add_argument('seat_address')
    parser.add_argument('--ready')


def run_seat_replace_top(argv: list[str], *, confirm=None) -> int:
    parser = ArgumentParser(prog='adt seat replace-top')
    _replace_top_args(parser)
    return _replace_top(parser.parse_args(argv), confirm)


def add_commands(subparsers, *, resolver=None, confirm=None):
    claim = subparsers.add_parser('claim')
    _claim_args(claim)
    claim.set_defaults(handler=lambda args: _claim(args, resolver))
    issue = subparsers.add_parser('issue')
    _issue_args(issue)
    issue.set_defaults(handler=lambda args: _issue(args, resolver))
    replace = subparsers.add_parser('replace')
    _issue_args(replace)
    replace.set_defaults(handler=lambda args: _issue(args, resolver, operation='seat.replace'))
    replace_top = subparsers.add_parser('replace-top')
    _replace_top_args(replace_top)
    replace_top.set_defaults(handler=lambda args: _replace_top(args, confirm))
