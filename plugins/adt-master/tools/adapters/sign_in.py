"""Sign a host session in after writing its seat record."""
from collections.abc import Callable, Mapping
import os
from pathlib import Path
import sys
import time
from typing import Literal
import uuid

from relay_engine import api_client, strings
from relay_engine.adt_cli import CommandGroup
from relay_engine.api_client import (
    ApiClient, ApiErrorValue, EndpointUnavailable, LocalRefusal, ReadyFile,
    SeatKey,
)

from . import resolver, seat_record
from .seat_record import SeatTransaction


SEAT_CHANGED_LINES: Mapping[tuple[str, str], str] = {
    ("ended", "done"): "refused: this key's seat changed while signing in; that session was ended and this session's seat record is as it was; run this again",
    ("not_established", "done"): "refused: this key's seat changed while signing in; ending that session failed or got no answer, so it may still be signed in; this session's seat record is as it was; run this again",
    ("ended", "failed"): "refused: this key's seat changed while signing in; that session was ended, but this session's seat record could not be put back; run this again",
    ("not_established", "failed"): "refused: this key's seat changed while signing in; ending that session failed or got no answer, so it may still be signed in, and this session's seat record could not be put back; run this again",
}
RESTORE_FAILED_LINE = "refused: this session's seat record could not be put back; run this again"
WRITE_FAILED_KIND = "seat_record_write_failed"
_monotonic = time.monotonic


def identity_matches(identified: Mapping, answer: Mapping) -> bool:
    return all(identified[field] == answer[field] for field in ("seat_id", "project_id"))


def _restore(tx: SeatTransaction) -> Literal["done", "failed"]:
    try:
        tx.restore()
    except Exception:
        return "failed"
    return "done"


def end_and_restore(
    client: ApiClient, key: SeatKey, answer: Mapping, tx: SeatTransaction, *,
    operation_key: str, deadline: float,
) -> tuple[Literal["ended", "not_established"], Literal["done", "failed"]]:
    end = "not_established"
    try:
        if _monotonic() < deadline:
            value = client.call("session.end", {
                "key_id": key.key_id, "key_secret": key.key_secret,
                "session_id": answer["session_id"], "operation_key": operation_key,
            }, deadline=deadline)
            if isinstance(value, Mapping) and value.get("ended_at") is not None:
                end = "ended"
    except Exception:
        pass
    finally:
        restore = _restore(tx)
    return end, restore


def _json(value: Mapping) -> str:
    return str(strings.machine_result(value)) + "\n"


def render_client_value(value: Mapping | ApiErrorValue, *, operation_key: str) -> tuple[int, str, str]:
    if isinstance(value, ApiErrorValue):
        body = {"code": value.code, "class": value.cls, "cause": dict(value.cause),
                "remedy": value.remedy}
        if value.code == "E_API_UNAVAILABLE":
            return 75, "", _json({**body, "outcome": "not_performed"})
        return 1, "", _json(body)
    return 0, _json(value), ""


def render_client_fault(error: LocalRefusal | EndpointUnavailable, *,
                        operation_key: str) -> tuple[int, str, str]:
    if isinstance(error, LocalRefusal):
        return 1, "", _json({"local": error.kind})
    body = {"outcome": error.outcome}
    if error.outcome == "unknown":
        body["operation_key"] = operation_key
    return 75, "", _json(body)


def _emit(result: tuple[int, str, str]) -> int:
    status, stdout, stderr = result
    if stdout:
        sys.stdout.write(stdout)
    if stderr:
        sys.stderr.write(stderr)
    return status


def _refuse(tx: SeatTransaction, result: tuple[int, str, str]) -> int:
    restored = _restore(tx)
    status = _emit(result)
    if restored == "failed":
        sys.stderr.write(RESTORE_FAILED_LINE + "\n")
    return status


def run_sign_in(args, environ, *, open_client: Callable[[ReadyFile], ApiClient],
                home: Path, clock) -> int:
    operation_key = args.operation_key if args.operation_key is not None else str(uuid.uuid4())
    window_loaded = False
    window_session = None

    def window():
        nonlocal window_loaded, window_session
        if not window_loaded:
            window_session = resolver.window_session(environ, os.getpid(), home=home)
            window_loaded = True
        return window_session

    try:
        key_path = resolver.resolve_key_path(args.key, environ, window)
        if key_path is None:
            raise LocalRefusal("no_session")
        key = api_client.read_key_file(key_path)
        ready_path = args.ready if args.ready is not None else environ.get("ADT_READY_FILE")
        if ready_path is None and (record := window()) is not None:
            ready_path = record.ready_path
        ready = api_client.read_ready_file(ready_path)
        with seat_record.transaction(args.host, args.host_session_id, home=home) as tx:
            client = None
            try:
                try:
                    client = open_client(ready)
                    identified = client.identify(key)
                except (LocalRefusal, EndpointUnavailable) as error:
                    return _refuse(tx, render_client_fault(error, operation_key=operation_key))
                if isinstance(identified, ApiErrorValue):
                    return _refuse(tx, render_client_value(identified, operation_key=operation_key))
                try:
                    tx.write(identified["seat_id"], identified["seat_address"], identified["project_id"])
                except (OSError, ValueError, seat_record.SeatRecordUnreadable):
                    return _emit((1, "", _json({"local": WRITE_FAILED_KIND})))
                try:
                    answer = client.sign_in(key, args.host, args.host_session_id, operation_key)
                except (LocalRefusal, EndpointUnavailable) as error:
                    return _refuse(tx, render_client_fault(error, operation_key=operation_key))
                if isinstance(answer, ApiErrorValue):
                    return _refuse(tx, render_client_value(answer, operation_key=operation_key))
                if not identity_matches(identified, answer):
                    outcome = end_and_restore(client, key, answer, tx,
                                              operation_key=str(uuid.uuid4()), deadline=clock() + 5.0)
                    return _emit((1, "", SEAT_CHANGED_LINES[outcome] + "\n"))
                return _emit(render_client_value(answer, operation_key=operation_key))
            finally:
                if client is not None:
                    client.close()
    except (LocalRefusal, EndpointUnavailable) as error:
        return _emit(render_client_fault(error, operation_key=operation_key))
    except (OSError, ValueError, seat_record.SeatRecordBusy, seat_record.SeatRecordUnreadable):
        return _emit((1, "", _json({"local": WRITE_FAILED_KIND})))


def _command(args) -> int:
    return run_sign_in(args, os.environ, open_client=ApiClient.open, home=Path.home(),
                       clock=time.monotonic)


def _build(commands) -> None:
    parser = commands.add_parser("sign-in")
    parser.add_argument("--host", choices=("claude-code", "codex"), required=True)
    parser.add_argument("--host-session-id", required=True)
    parser.add_argument("--operation-key")
    parser.add_argument("--key")
    parser.add_argument("--ready")
    parser.set_defaults(handler=_command)


SIGN_IN_GROUP = CommandGroup("sign-in", _build)
