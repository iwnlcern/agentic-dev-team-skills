"""Explicit foreground service, relay and session commands."""
import argparse
import base64
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
import fcntl
import hashlib
import os
from pathlib import Path
import resource
import sys
import time
import unicodedata
import uuid

from relay_engine import api_client, api_service, approval_seal, serve_diagnostics, strings, store_layout, version


@dataclass(frozen=True)
class CommandGroup:
    name: str
    build: Callable[[argparse._SubParsersAction], None]
    engine_subcommands: bool = False


@dataclass(frozen=True)
class WindowSession:
    key_path: str
    session_id: str
    ready_path: str | None


WindowResolver = Callable[[], WindowSession | None]
NotifierFactory = Callable[[str | None, api_service.ApiService], None]


def _bridge_port(value):
    port = int(value)
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError('expected a port from 0 to 65535')
    return port


def _decimal_arg(text):
    if not text.isascii() or not text.isdecimal():
        raise argparse.ArgumentTypeError('expected decimal digits')
    return text


def local_midnight_ms(text: str) -> int:
    if len(text) != 8 or not text.isascii() or not text.isdecimal():
        raise ValueError('expected YYYYMMDD')
    midnight = datetime(int(text[:4]), int(text[4:6]), int(text[6:]))
    return int(midnight.timestamp()) * 1000


def _status_command(args):
    from relay_engine.lifecycle_cli import run_status

    return run_status(args.store_root, as_json=args.json)


def _lifecycle_command(args):
    from relay_engine.lifecycle_cli import CommandIO, run_act

    return run_act(args.engine_command, args.store_root, args.project, io=CommandIO(**args.lifecycle_hooks))


def _parser(groups):
    parser = argparse.ArgumentParser(prog='adt')
    commands = parser.add_subparsers(dest='command', required=True)
    engine = commands.add_parser('engine').add_subparsers(dest='engine_command', required=True)
    serve = engine.add_parser('serve')
    serve.add_argument('--store-root', required=True)
    serve.add_argument('--seal-root', metavar='PATH')
    serve.add_argument('--bridge-port', type=_bridge_port)
    serve.add_argument('--terminal-notifier', metavar='PATH')
    status = engine.add_parser('status')
    status.add_argument('--store-root', metavar='PATH')
    status.add_argument('--json', action='store_true')
    status.set_defaults(handler=_status_command)
    for act in ('start', 'stop'):
        command = engine.add_parser(act)
        command.add_argument('--store-root', metavar='PATH')
        command.add_argument('--project', metavar='NAME')
        command.set_defaults(handler=_lifecycle_command)
    submit = commands.add_parser('submit')
    submit.add_argument('draft')
    submit.add_argument('--submission-key')
    sign_out = commands.add_parser('sign-out')
    sign_out.add_argument('--operation-key')
    read = commands.add_parser('read')
    read.add_argument('relay_id')
    read.add_argument('--source-project', metavar='P')
    inbox = commands.add_parser('inbox')
    inbox.add_argument('seat_address')
    inbox.add_argument('--since', type=local_midnight_ms, metavar='YYYYMMDD')
    inbox.add_argument('--before-handle', type=_decimal_arg, metavar='N')
    inbox.add_argument('--limit', type=_decimal_arg, default='100', metavar='N')
    inbox.add_argument('--json', action='store_true')
    inbox.add_argument('--ready')
    inbox_foreign = commands.add_parser('inbox-foreign')
    inbox_foreign.add_argument('--since', type=local_midnight_ms, metavar='YYYYMMDD')
    inbox_foreign.add_argument('--before-seq', type=_decimal_arg, metavar='N')
    inbox_foreign.add_argument('--limit', type=_decimal_arg, default='100', metavar='N')
    inbox_foreign.add_argument('--json', action='store_true')
    for command in (submit, sign_out, read, inbox_foreign):
        command.add_argument('--session-id')
        command.add_argument('--key')
        command.add_argument('--ready')
    for group in groups:
        group.build(engine if group.engine_subcommands else commands)
    return parser


def _resolve(args, resolver):
    record = None
    flags = (args.key, args.session_id)
    environment = (os.environ.get('ADT_KEY_FILE'), os.environ.get('ADT_SESSION_ID'))
    pair = None
    for tier in (flags, environment):
        if any(value is not None for value in tier):
            if not all(value is not None for value in tier):
                raise api_client.LocalRefusal('mixed_credentials')
            pair = tier
            break
    ready = args.ready if args.ready is not None else os.environ.get('ADT_READY_FILE')
    if resolver is not None and (pair is None or ready is None):
        record = resolver()
    if pair is None:
        if record is None:
            raise api_client.LocalRefusal('no_session')
        pair = (record.key_path, record.session_id)
        if not all(value is not None for value in pair):
            raise api_client.LocalRefusal('mixed_credentials')
    if ready is None and record is not None:
        ready = record.ready_path
    return pair[0], pair[1], ready


def _refusal(value):
    if isinstance(value, api_client.ApiErrorValue):
        result = {'code': value.code, 'class': value.cls, 'cause': dict(value.cause), 'remedy': value.remedy}
        strings.emit('stderr', 'adt-refusal', result=strings.machine_result(result))
        return 75 if value.code == 'E_API_UNAVAILABLE' else 1
    strings.emit('stdout', 'command-result', result=strings.machine_result(value))
    return 0


_DISPLAY_ESCAPE = frozenset({'Cc', 'Cf', 'Cs', 'Co', 'Cn', 'Zl', 'Zp', 'Zs'})
_READ_FIELDS = ('handle', 'kind', 'sender', 'to', 'cc', 'subject', 'parent', 'parent_id',
                'verdict', 'needs', 'created_at', 'imported')


def printable(text: str) -> str:
    chars = []
    for char in text:
        code = ord(char)
        if (code < 32 or 127 <= code <= 159
                or char != ' ' and unicodedata.category(char) in _DISPLAY_ESCAPE):
            chars.append(f'\\u{code:04x}')
        else:
            chars.append(char)
    return ''.join(chars)


def _open_read_endpoint(path):
    try:
        return api_client.ApiClient.open(api_client.read_ready_file(path))
    except api_client.LocalRefusal as error:
        if error.kind == 'ready_file_mismatch':
            raise api_client.EndpointUnavailable('endpoint_mismatch') from None
        if error.kind == 'ready_file_invalid':
            try:
                Path(path).lstat()
            except FileNotFoundError:
                raise api_client.EndpointUnavailable('not_performed') from None
            except OSError:
                pass
        raise


def read_command(args: argparse.Namespace, resolver: WindowResolver | None) -> int:
    key_path, session_id, ready_path = _resolve(args, resolver)
    key = api_client.read_key_file(key_path)
    client = _open_read_endpoint(ready_path)
    try:
        resumed = client.call('session.resume', {
            'key_id': key.key_id, 'key_secret': key.key_secret, 'session_id': session_id,
        })
        if isinstance(resumed, api_client.ApiErrorValue):
            return _refusal(resumed)
        request = {'relay_id': args.relay_id}
        if args.source_project is not None:
            request['source_project'] = args.source_project
        result = client.call('relay.read', request)
    finally:
        client.close()
    if isinstance(result, api_client.ApiErrorValue):
        return _refusal(result)

    for key in _READ_FIELDS:
        value = result['envelope'][key]
        if isinstance(value, list):
            value = ', '.join(value)
        strings.emit('stdout', 'adt-read-field', key=key,
                     value=printable('-' if value is None else value))
    if args.source_project is not None:
        strings.emit('stdout', 'adt-read-field', key='source_project',
                     value=printable(args.source_project))
    if result['envelope'].get('parent_project') is not None:
        strings.emit('stdout', 'adt-read-field', key='parent_project',
                     value=printable(result['envelope']['parent_project']))
    for pointer in result['unopened']:
        strings.emit('stdout', 'adt-read-unopened', relay_id=printable(pointer['relay_id']),
                     handle=printable(pointer['handle']))
    for line in result['refs']:
        strings.emit('stdout', 'adt-read-ref', ordinal=printable(line['ordinal']),
                     spelling=printable(line['spelling']))
    for finding in result['findings']:
        visible = {key: printable(finding[key])
                   for key in ('handle', 'severity', 'status', 'summary')}
        if finding['check'] is None:
            strings.emit('stdout', 'adt-read-finding-unchecked', **visible)
        else:
            strings.emit('stdout', 'adt-read-finding', check=printable(finding['check']), **visible)
    strings.emit('stdout', 'adt-read-body-start')
    strings.emit_verbatim(sys.stdout.buffer, base64.b64decode(result['body_base64'], validate=True))
    return 0


def _pr_number(value):
    digits = _decimal_arg(value).lstrip('0')
    if not digits or len(digits) > 19 or int(digits) >= 1 << 63:
        raise argparse.ArgumentTypeError('expected a PR number from 1 to 9223372036854775807')
    return digits


def pr_group(*, resolve_checkout, run_gh, resolver=None):
    def build(commands):
        pr = commands.add_parser('pr')
        subcommands = pr.add_subparsers(dest='pr_command', required=True)
        claim = subcommands.add_parser('claim')
        claim.add_argument('--repository', required=True, metavar='ID')
        claim.add_argument('--pr', required=True, type=_pr_number, metavar='N')
        claim.add_argument('--head', required=True, metavar='SHA')
        slip = subcommands.add_parser('request-slip')
        slip.add_argument('--claim', required=True, metavar='ID')
        for command in (claim, slip):
            command.set_defaults(key=None, session_id=None, ready=None,
                                 handler=lambda args: _pr_command(
                                     args, resolve_checkout=resolve_checkout,
                                     run_gh=run_gh, resolver=resolver))
    return CommandGroup('pr', build)


def _pr_refusal(code, remedy):
    strings.emit('stderr', 'adt-local-refusal',
                 result=strings.machine_result({'local': code, 'remedy': remedy}))
    return 1


def _pr_claim_args(args, client, *, resolve_checkout, run_gh):
    cwd = os.getcwd()
    common = resolve_checkout(cwd)
    if common is None:
        return _pr_refusal('pr-checkout', 'Run this command from a registered checkout.')
    route = client.call('checkout.route', {'git_common_dir': common})
    if isinstance(route, api_client.ApiErrorValue):
        return _refusal(route)
    if route['registered'] != 'true' or route['open_on_inode'] != 'true':
        return _pr_refusal('pr-checkout', 'Run this command from a registered checkout open on its inode.')
    if route['repository_id'] != args.repository:
        checkout_id = route['repository_id'] if route['repository_id'] is not None else '(none)'
        return _pr_refusal('pr-repository-mismatch',
                           f'Requested repository ID {args.repository} differs from checkout repository ID {checkout_id}.')
    failure, reply = run_gh(args.pr, cwd=cwd)
    if failure is not None:
        return _pr_refusal(*failure)
    if reply['headRefOid'] != args.head:
        return _pr_refusal('pr-head-mismatch',
                           f'PR head {reply["headRefOid"]} differs from requested head {args.head}. '
                           'The PR may belong to another repository.')
    return {'repository_id': args.repository, 'pr': args.pr, 'head': args.head,
            'head_branch': reply['headRefName'], 'target_branch': reply['baseRefName']}


def _pr_command(args, *, resolve_checkout, run_gh, resolver):
    key_path, session_id, ready_path = _resolve(args, resolver)
    client = _open_read_endpoint(ready_path)
    try:
        if args.pr_command == 'claim':
            operation = 'authority.pr-claim'
            payload = _pr_claim_args(args, client, resolve_checkout=resolve_checkout, run_gh=run_gh)
            if isinstance(payload, int):
                return payload
        else:
            operation = 'authority.pr-slip-request'
            payload = {'claim_id': args.claim}
        key = api_client.read_key_file(key_path)
        resumed = client.call('session.resume', {
            'key_id': key.key_id, 'key_secret': key.key_secret, 'session_id': session_id,
        })
        if isinstance(resumed, api_client.ApiErrorValue):
            return _refusal(resumed)
        result = client.call(operation, payload)
    finally:
        client.close()
    status = _refusal(result)
    if status:
        return status
    return 0 if result.get('outcome') == 'claimed' or result.get('decision') in {'allow', 'held'} else 1


def _inbox_stamp(row):
    return time.strftime('%Y%m%d-%H%M%S', time.localtime(int(row['created_at']) // 1000))


def _print_inbox(seat_address, result, ranged):
    counts = {key: printable(result[key]) for key in ('total', 'answered', 'unanswered', 'imported')}
    counts['seat_address'] = printable(seat_address)
    rows = result['rows']
    if result['truncated'] == 'true':
        counts.update(shown=str(len(rows)), lowest=printable(rows[-1]['handle']))
        if ranged:
            strings.emit('stdout', 'adt-inbox-counts-range-more', **counts)
        else:
            strings.emit('stdout', 'adt-inbox-counts-more', **counts)
    elif ranged:
        strings.emit('stdout', 'adt-inbox-counts-range', **counts)
    else:
        strings.emit('stdout', 'adt-inbox-counts', **counts)
    for row in rows:
        visible = {key: printable(row[key]) for key in ('handle', 'relay_id', 'state', 'needs', 'sender')}
        visible['stamp'] = printable(_inbox_stamp(row))
        if row['subject_over_bound'] == 'true':
            strings.emit('stdout', 'adt-inbox-row-hidden', **visible)
        else:
            strings.emit('stdout', 'adt-inbox-row', subject=printable(row['subject']), **visible)


def inbox_command(args: argparse.Namespace, resolver: WindowResolver | None) -> int:
    ready = args.ready if args.ready is not None else os.environ.get('ADT_READY_FILE')
    if ready is None and resolver is not None:
        window = resolver()
        if window is not None:
            ready = window.ready_path
    request = {'seat_address': args.seat_address, 'limit': args.limit}
    if args.since is not None:
        request['since_ms'] = str(args.since)
    if args.before_handle is not None:
        request['before_handle'] = args.before_handle
    client = _open_read_endpoint(ready)
    try:
        result = client.call('relay.inbox', request)
    finally:
        client.close()
    if isinstance(result, api_client.ApiErrorValue):
        return _refusal(result)
    if args.json:
        _refusal(dict(result, seat_address=args.seat_address))
    else:
        _print_inbox(args.seat_address, result,
                     args.since is not None or args.before_handle is not None)
    return 3 if result['unanswered'] != '0' else 0


def _show_path(path):
    absolute = os.path.abspath(path)
    if strings._is_show_absolute(absolute):
        return absolute
    raw = os.fsencode(absolute)
    return strings.rejected_value(hashlib.sha256(raw).hexdigest()[:12], len(raw))


def _serve_refusal(error, root):
    path = _show_path(root)
    if isinstance(error, store_layout.LayoutFault):
        if error.cause == 'missing':
            if os.path.isdir(root):
                strings.emit('stderr', 'serve-no-catalogue', path=path)
            else:
                strings.emit('stderr', 'serve-no-folder', path=path)
        else:
            strings.emit('stderr', 'serve-store-unreadable', path=path, cause=error.cause)
    elif isinstance(error, version.FingerprintError):
        strings.emit('stderr', 'serve-install-mismatch', path=path, cause=str(error))
    elif error.reason == 'store_locked':
        strings.emit('stderr', 'serve-store-locked', path=path)
    elif error.reason in ('start_fault', 'catalogue_unopenable', 'store_held',
                          'seal_root_required', 'seal_root_not_allowed', 'seal_install_incomplete'):
        strings.emit('stderr', 'serve-store-unreadable', path=path, cause=error.reason)
        if error.reason == 'store_held':
            return 75
    elif error.reason == 'ledger_unavailable' and error.project is not None:
        strings.emit('stderr', 'serve-project-unavailable', path=path, project=error.project)
    elif error.reason == 'ledger_unavailable':
        strings.emit('stderr', 'serve-store-unreadable', path=path, cause=error.reason)
    elif error.reason == 'runtime_dir_unsafe':
        if error.runtime is None:
            strings.emit('stderr', 'serve-runtime-unnamed', path=path)
        else:
            strings.emit('stderr', 'serve-runtime-unsafe', path=path, runtime=_show_path(error.runtime))
    else:
        reason = str(error) if error.reason == 'console_page_unavailable' else error.reason
        strings.emit('stderr', 'serve-install-incomplete', path=path, reason=reason)
    return 1


def _private_store_channels():
    channels = []
    try:
        for name, access in (('ADT_PRIVATE_IDLE_FD', os.O_RDONLY),
                             ('ADT_PRIVATE_RETIREMENT_FD', os.O_WRONLY)):
            value = os.environ.pop(name, None)
            if value is None:
                channels.append(None)
                continue
            if not value.isascii() or not value.isdecimal() or len(value) > 9:
                raise ValueError('invalid private channel')
            fd = int(value)
            if fd < 3 or fd in channels or fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != access:
                raise ValueError('invalid private channel')
            channels.append(fd)
            os.set_inheritable(fd, False)
    except (ValueError, OSError) as error:
        for fd in channels:
            if fd is not None:
                os.close(fd)
        raise store_layout.LayoutFault('idle-receipt-invalid') from error
    return channels


def _darwin_open_file_ceiling():
    import ctypes

    query = ctypes.CDLL(None, use_errno=True).sysctlbyname
    query.argtypes = (ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                      ctypes.c_void_p, ctypes.c_size_t)
    query.restype = ctypes.c_int
    value = ctypes.c_int()
    size = ctypes.c_size_t(ctypes.sizeof(value))
    if query(b'kern.maxfilesperproc', ctypes.byref(value), ctypes.byref(size), None, 0) != 0:
        raise OSError(ctypes.get_errno(), 'could not read Darwin open-file ceiling')
    if size.value != ctypes.sizeof(value) or value.value <= 0:
        raise ValueError('invalid Darwin open-file ceiling')
    return value.value


def _raise_serve_open_file_limit():
    limit = resource.RLIMIT_NOFILE
    soft, hard = resource.getrlimit(limit)
    failed = False
    try:
        target = hard
        if sys.platform == 'darwin':
            ceiling = _darwin_open_file_ceiling()
            target = ceiling if hard == resource.RLIM_INFINITY else min(hard, ceiling)
        if soft != resource.RLIM_INFINITY and (target == resource.RLIM_INFINITY or target > soft):
            resource.setrlimit(limit, (target, hard))
    except (OSError, ValueError):
        failed = True
    return resource.getrlimit(limit)[0], failed


def read_draft(path):
    try:
        with open(path, 'rb') as stream:
            data = stream.read(131073)
    except OSError:
        raise api_client.LocalRefusal('draft_unreadable') from None
    if len(data) > 131072:
        raise api_client.LocalRefusal('draft_too_large')
    return data


def main(argv: Sequence[str], *, groups: Sequence[CommandGroup] = (),
         resolver: WindowResolver | None = None, queue_notifier: NotifierFactory | None = None,
         stop_report=None, installed_serve_process: bool = False, lifecycle_hooks=None) -> int:
    try:
        args = _parser(groups).parse_args(list(argv))
    except SystemExit as error:
        return int(error.code)
    except Exception as error:
        return _unexpected_error(error)
    if getattr(args, 'handler', None) is _lifecycle_command:
        args.lifecycle_hooks = {} if lifecycle_hooks is None else lifecycle_hooks
    if getattr(args, 'handler', None) is _status_command:
        # Status translates only its approved local refusals, not observer defects.
        return _status_command(args)
    if args.command != 'engine' or args.engine_command != 'serve':
        return _dispatch(args, resolver, queue_notifier, stop_report, installed_serve_process)
    # Only the serve binds a sink; it writes only into a born store root, and the unbind
    # follows the last-resort handler, so an exception that ends the serve is kept.
    # The store's one spelling of its root lets the sink's no-follow open name that root.
    strings.set_diagnostic_sink(serve_diagnostics.ServeSink(store_layout.resolve_root(args.store_root)))
    try:
        return _dispatch(args, resolver, queue_notifier, stop_report, installed_serve_process)
    finally:
        strings.set_diagnostic_sink(None)


def _unexpected_error(error):
    strings.report_diagnostic(error)
    strings.emit('stderr', 'unexpected-error')
    return 1


def _dispatch(args, resolver, queue_notifier, stop_report, installed_serve_process):
    retry = {}
    try:
        if hasattr(args, 'handler'):
            return args.handler(args)
        if args.command == 'engine':
            try:
                seal_root = approval_seal.resolve_seal_root(args.store_root, args.seal_root)
            except ValueError as error:
                return _serve_refusal(api_service.ServiceStartRefused(str(error)), args.store_root)
            try:
                idle_fd, retire_fd = _private_store_channels()
            except store_layout.LayoutFault as error:
                return _serve_refusal(error, args.store_root)
            startup_socket = os.environ.pop('ADT_PRIVATE_START_SOCKET', None)
            use_notifier = args.bridge_port is not None
            setup = None
            if use_notifier and queue_notifier is not None:
                setup = lambda service: queue_notifier(args.terminal_notifier, service)
            limits = _raise_serve_open_file_limit() if installed_serve_process else None
            service = api_service.ApiService(args.store_root,
                                             clock=lambda: time.time_ns() // 1000000,
                                             bridge_port=args.bridge_port, stop_report=stop_report,
                                             seal_root=seal_root,
                                             idle_fd=idle_fd, retirement_fd=retire_fd,
                                             startup_socket=startup_socket,
                                             notifier_setup=setup,
                                             notifier_mode='configured' if use_notifier else 'off')
            try:
                service.arm_foreground(process_owner=True)
                try:
                    path = service.start()
                except (api_service.ServiceStartRefused, store_layout.LayoutFault, version.FingerprintError) as error:
                    return _serve_refusal(error, args.store_root)
                if path is not None and not service.is_stopping():
                    if limits is not None:
                        limit, failed = limits
                        strings.emit('stderr', 'serve-open-file-soft-limit', limit=limit)
                        if failed:
                            strings.emit('stderr', 'serve-open-file-raise-failed')
                    strings.emit('stdout', 'adt-ready', path=path)
                    service.serve_forever()
                return 0
            finally:
                service.stop()
        if args.command == 'read':
            return read_command(args, resolver)
        if args.command == 'inbox':
            return inbox_command(args, resolver)
        if args.command == 'inbox-foreign':
            return inbox_foreign_command(args, resolver)
        key_path, session_id, ready_path = _resolve(args, resolver)
        key = api_client.read_key_file(key_path)
        credentials = {'key_id': key.key_id, 'key_secret': key.key_secret, 'session_id': session_id}
        if args.command == 'submit':
            data = read_draft(args.draft)
            submission_key = (args.submission_key if args.submission_key is not None
                              else 'sha256:' + hashlib.sha256(data).hexdigest())
            retry = {'submission_key': submission_key}
        else:
            operation_key = args.operation_key if args.operation_key is not None else str(uuid.uuid4())
            retry = {'operation_key': operation_key}
        ready = api_client.read_ready_file(ready_path)
        client = api_client.ApiClient.open(ready)
        try:
            if args.command == 'submit':
                resumed = client.call('session.resume', credentials)
                if isinstance(resumed, api_client.ApiErrorValue):
                    return _refusal(resumed)
                result = client.call('relay.submit', {'draft_base64': base64.b64encode(data).decode('ascii'),
                                                      'submission_key': submission_key})
            else:
                end_args = dict(credentials, operation_key=operation_key)
                result = client.call('session.end', end_args)
                if (isinstance(result, api_client.ApiErrorValue)
                        and result.cause.get('kind') == 'not_signed_in'):
                    resumed = client.call('session.resume', credentials)
                    if isinstance(resumed, api_client.ApiErrorValue):
                        return _refusal(resumed)
                    result = client.call('session.end', end_args)
            return _refusal(result)
        finally:
            client.close()
    except api_client.LocalRefusal as error:
        result = {'local': error.kind}
        if error.kind == 'no_session':
            result['remedy'] = 'run adt connect'
        strings.emit('stderr', 'adt-local-refusal', result=strings.machine_result(result))
        return 1
    except api_client.EndpointUnavailable as error:
        strings.emit('stderr', 'adt-unknown-outcome',
                     result=strings.machine_result({'outcome': error.outcome, **retry}))
        return 75
    except SystemExit as error:
        return int(error.code)
    except Exception as error:
        return _unexpected_error(error)


def _print_inbox_foreign(result):
    rows = result['rows']
    if result['next_before_seq'] is None:
        strings.emit('stdout', 'adt-inbox-foreign-counts', shown=str(len(rows)))
    else:
        strings.emit('stdout', 'adt-inbox-foreign-counts-more', shown=str(len(rows)),
                     next=printable(result['next_before_seq']))
    for row in rows:
        visible = {key: printable(row[key])
                   for key in ('handle', 'relay_id', 'state', 'needs', 'sender', 'source_project')}
        visible['stamp'] = printable(_inbox_stamp(row))
        if row['subject_over_bound'] == 'true':
            strings.emit('stdout', 'adt-inbox-foreign-row-hidden', **visible)
        else:
            strings.emit('stdout', 'adt-inbox-foreign-row', subject=printable(row['subject']), **visible)


def inbox_foreign_command(args: argparse.Namespace, resolver: WindowResolver | None) -> int:
    key_path, session_id, ready_path = _resolve(args, resolver)
    key = api_client.read_key_file(key_path)
    request = {'limit': args.limit}
    if args.since is not None:
        request['since_ms'] = str(args.since)
    if args.before_seq is not None:
        request['before_seq'] = args.before_seq
    client = _open_read_endpoint(ready_path)
    try:
        resumed = client.call('session.resume', {
            'key_id': key.key_id, 'key_secret': key.key_secret, 'session_id': session_id,
        })
        if isinstance(resumed, api_client.ApiErrorValue):
            return _refusal(resumed)
        result = client.call('relay.inbox-foreign', request)
    finally:
        client.close()
    if isinstance(result, api_client.ApiErrorValue):
        return _refusal(result)
    if args.json:
        _refusal(result)
    else:
        _print_inbox_foreign(result)
    return 3 if any(row['state'] == 'unanswered' for row in result['rows']) else 0
