"""The hook's bounded Authority probe and act command."""
import argparse
from collections.abc import Callable
from contextlib import ExitStack
from contextvars import ContextVar
import errno
import json
import os
import sys
from pathlib import Path
import time
from typing import TextIO

from relay_engine import api_client, lifecycle_paths, slips, store_layout
from relay_engine.adt_cli import CommandGroup


DEFAULT_DEADLINE_MS = 10_000
_UINT64_MAX = (1 << 64) - 1
_EXITS = {'allow': 0, 'deny': 1, 'held': 2, 'no-seat': 3, 'unavailable': 4,
          'usage': 5, 'seat': 6}
_ANSWER_KEYS = ('outcome', 'code', 'reason', 'unblocker', 'remedy')
_resolver_deadline = ContextVar('act_resolver_deadline', default=None)


def _clock_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def resolve_timeout() -> float:
    """Remaining time for the launcher's Git call."""
    deadline = _resolver_deadline.get()
    if deadline is None:
        return DEFAULT_DEADLINE_MS / 1000
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError()
    return remaining


def _ready() -> api_client.ReadyFile:
    # Locate the selected owner's ready file without a second socket handshake.
    # The runtime can be outside the stable bridge directory when no bridge runs.
    try:
        with ExitStack() as stack:
            directory = lifecycle_paths._open_directory(stack, store_layout.production_root())
            live = lifecycle_paths._read_metadata(directory, lifecycle_paths._LIVE_LOCATOR, 8192)
            arm = store_layout.IncumbentGuard._parse_record(store_layout._canonical_frame(live['arm']))
            record = lifecycle_paths._read_metadata(directory, store_layout._INCUMBENT,
                                                    store_layout._INCUMBENT_LIMIT)
            root = os.fstat(directory)
            if record != live['arm'] or arm.phase != 'armed' or tuple(arm.root) != (root.st_dev, root.st_ino):
                raise ValueError('wrong_live_epoch')
            lock = os.stat(arm.lock_name, dir_fd=directory, follow_symlinks=False)
            if store_layout._owned_inode(lock) != arm.lock:
                raise ValueError('wrong_live_lock')
            runtime = lifecycle_paths._open_directory(stack, arm.owner.runtime)
            actual = os.fstat(runtime)
            ready_info = os.stat('ready.json', dir_fd=runtime, follow_symlinks=False)
            if (live['runtime'] != [actual.st_dev, actual.st_ino]
                    or live['ready'] != [ready_info.st_dev, ready_info.st_ino]):
                raise ValueError('wrong_live_runtime')
            ready = api_client.read_ready_file(str(Path(arm.owner.runtime) / 'ready.json'))
            if (ready.store_id, ready.pid, ready.socket, ready.build_id, ready.schema_digest) != (
                    arm.store, arm.owner.pid, str(Path(arm.owner.runtime) / 'api.sock'),
                    live['build'], live['schema']):
                raise ValueError('wrong_live_endpoint')
            return ready
    except (KeyError, OSError, TypeError, ValueError, store_layout.LayoutFault,
            lifecycle_paths.HeldMetadataUnavailable):
        raise api_client.LocalRefusal('ready_file_invalid') from None


def _connect(*, deadline):
    return api_client.ApiClient.open(_ready(), deadline=deadline)


def _line(outcome, code=None, reason=None, unblocker=None, remedy=None, **extra):
    return dict(outcome=outcome, code=code, reason=reason, unblocker=unblocker, remedy=remedy, **extra)


def _unavailable(code):
    reason, remedy = slips.unavailable_words(code)
    return _line('unavailable', code, reason, None, remedy)


def _write_result(out: TextIO | None, answer) -> int:
    # This stream carries a machine reply, never an uncatalogued user message.
    if out is None:
        out = sys.stdout
    exit_code = _EXITS[answer['outcome']]
    try:
        out.write(json.dumps(answer, separators=(',', ':'), allow_nan=False) + '\n')
        out.flush()
    except OSError as error:
        if not isinstance(error, BrokenPipeError) and error.errno != errno.EPIPE:
            raise
        if out is sys.__stdout__:
            # Prevent Python's final flush from changing the exit to 120.
            with open(os.devnull, 'w') as sink:
                os.dup2(sink.fileno(), out.fileno())
    return exit_code


def _uint64(value):
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _UINT64_MAX:
        return value
    if isinstance(value, str) and 0 < len(value) <= 20 and value.isascii() and value.isdecimal():
        number = int(value)
        if number <= _UINT64_MAX:
            return number
    raise ValueError('invalid_uint64')


def _host_session(value):
    if not 1 <= len(value) <= 256 or any(c.isspace() or not c.isprintable() for c in value):
        raise ValueError('invalid_host_session')


def _arguments(args, clock_ms):
    _host_session(args.host_session)
    if args.effect == 'lookup' and args.seat is not None:
        raise ValueError('recorded_lookup')
    if args.seat is not None and (not args.seat or '\x00' in args.seat
                                  or len(args.seat.encode('utf-8')) > 256):
        raise ValueError('invalid_seat')
    duration = _uint64(args.deadline_ms)
    if not duration or (args.effect != 'lookup' and (not args.checkout or not args.ref)):
        raise ValueError('empty_argument')
    pr = None if args.pr is None else str(_uint64(args.pr))
    return pr, _uint64(clock_ms() + duration)


def _query(args, *, resolve_common_dir, connect, clock_ms, pr, deadline_ms, out):
    found_seat = False

    def finish(answer):
        return _write_result(out, answer)

    client = None
    try:
        wire_deadline = str(deadline_ms)
        deadline = deadline_ms / 1000
        who = dict(host=args.host, host_session_id=args.host_session, deadline_at_ms=wire_deadline)
        try:
            client = connect(deadline=deadline)
        except api_client.LocalRefusal:
            return finish(_unavailable('no-service'))
        except api_client.EndpointUnavailable as error:
            if clock_ms() >= deadline_ms:
                return finish(_unavailable('deadline'))
            return finish(_unavailable('connect-refused' if error.outcome == 'not_performed' else 'fault'))
        reply = client.call('seat.find', who | {'record_seat_id': args.seat}, deadline=deadline)
        if isinstance(reply, api_client.ApiErrorValue):
            return finish(_unavailable('fault'))
        kind = reply['kind']
        found_seat = kind == 'seat'
        if kind == 'no-seat':
            if args.seat is not None:
                return finish(_unavailable('fault'))
            return finish(_line(kind))
        if kind == 'unanswerable':
            return finish(_unavailable(kind))
        if kind == 'not-current':
            reason, remedy = slips.session_not_current_words(reply['cause'], reply['project_id'])
            return finish(_line('held', 'authority.session-not-current', reason, 'operator', remedy))
        if not found_seat:
            return finish(_unavailable('fault'))
        if args.effect == 'lookup':
            return finish(_line('seat', seat=reply['seat_address'], project=reply['project_name']))
        token = _resolver_deadline.set(deadline)
        try:
            common_dir = resolve_common_dir(args.checkout)
        finally:
            _resolver_deadline.reset(token)
        effect = dict(kind=args.effect, ref=args.ref, head=args.head, pr=pr,
                      target=(args.target or None) if args.effect == 'pr-merge' else None)
        answer = client.call('authority.act', who | {
            'seat_id': reply['seat_id'], 'project_id': reply['project_id'],
            'git_common_dir': common_dir, 'effect': effect,
        }, deadline=deadline)
        if isinstance(answer, api_client.ApiErrorValue) or answer['outcome'] not in ('allow', 'deny', 'held'):
            return finish(_unavailable('seat-found-unavailable'))
        return finish({key: answer[key] for key in _ANSWER_KEYS})
    except (api_client.EndpointUnavailable, TimeoutError) as error:
        if found_seat:
            return _write_fault(out, 'seat-found-unavailable')
        try:
            late = isinstance(error, TimeoutError) or clock_ms() >= deadline_ms
        except (Exception, KeyboardInterrupt):
            late = False
        return _write_fault(out, 'deadline' if late else 'fault')
    except (Exception, KeyboardInterrupt):
        return _write_fault(out, 'seat-found-unavailable' if found_seat else 'fault')
    finally:
        if client is not None:
            # Close errors do not change a reply already read from the engine.
            try:
                client.close()
            except (Exception, KeyboardInterrupt):
                pass


def _write_fault(out, code):
    try:
        return _write_result(out, _unavailable(code))
    except (Exception, KeyboardInterrupt):
        return _EXITS['unavailable']


def run_act(args: argparse.Namespace, *, resolve_common_dir, connect: Callable[..., object],
            clock_ms: Callable[[], int], out: TextIO | None) -> int:
    try:
        pr, deadline_ms = _arguments(args, clock_ms)
    except (UnicodeError, ValueError):
        return _write_result(out, _line('usage'))
    except (Exception, KeyboardInterrupt):
        return _write_fault(out, 'fault')
    return _query(args, resolve_common_dir=resolve_common_dir, connect=connect, clock_ms=clock_ms,
                  pr=pr, deadline_ms=deadline_ms, out=out)


class _ActParser(argparse.ArgumentParser):
    def error(self, message):
        raise SystemExit(_write_result(None, _line('usage')))

    def parse_known_args(self, args=None, namespace=None):
        result, unknown = super().parse_known_args(args, namespace)
        if unknown:
            self.error('')
        return result, unknown


def act_group(resolve_common_dir: Callable[[str], str]) -> CommandGroup:
    def run(args):
        return run_act(args, resolve_common_dir=resolve_common_dir, connect=_connect,
                       clock_ms=_clock_ms, out=None)

    def build(commands):
        original = commands._parser_class
        try:
            commands._parser_class = _ActParser
            parser = commands.add_parser('act', allow_abbrev=False, add_help=False)
        finally:
            commands._parser_class = original
        parser.add_argument('--effect', choices=('commit', 'pr-merge', 'lookup'), required=True)
        parser.add_argument('--checkout', required=True)
        parser.add_argument('--ref', required=True)
        parser.add_argument('--head')
        parser.add_argument('--pr')
        parser.add_argument('--target')
        parser.add_argument('--host', choices=('claude-code', 'codex'), required=True)
        parser.add_argument('--host-session', required=True)
        record = parser.add_mutually_exclusive_group(required=True)
        record.add_argument('--seat')
        record.add_argument('--no-record', action='store_true')
        parser.add_argument('--deadline-ms', default=DEFAULT_DEADLINE_MS)
        parser.set_defaults(handler=run)

    return CommandGroup('act', build)
