"""Terminal clients for the local provisioning operations."""
from argparse import ArgumentParser
import os
import time

from relay_engine import api_client, strings
from relay_engine.adt_cli import _refusal, _resolve
from relay_engine.submit import new_uuid7


def _issue_args(parser):
    parser.add_argument('seat_address')
    parser.add_argument('--skill', required=True)
    parser.add_argument('--boot', required=True, dest='boot_relay_id')
    parser.add_argument('--key')
    parser.add_argument('--session-id')
    parser.add_argument('--ready')


def _issue(args, resolver):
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
            result = client.call('seat.issue', {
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


def add_commands(subparsers, *, resolver=None):
    claim = subparsers.add_parser('claim')
    _claim_args(claim)
    claim.set_defaults(handler=lambda args: _claim(args, resolver))
    issue = subparsers.add_parser('issue')
    _issue_args(issue)
    issue.set_defaults(handler=lambda args: _issue(args, resolver))
