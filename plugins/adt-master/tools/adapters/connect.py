"""Connect a host window using the seat-record transaction and one deadline."""
import os
from pathlib import Path
import sys
import time
import uuid

from relay_engine import api_client
from relay_engine.adt_cli import CommandGroup
from relay_engine.api_client import ApiClient, ApiErrorValue, EndpointUnavailable, LocalRefusal

from . import pending_ends, seat_record, store_lock, window, window_record
from .delivery_lines import arrival_line
from .sign_in import end_and_restore, identity_matches, render_client_fault, render_client_value

CONNECT_DEADLINE_S = 30.0
D1 = "adt connect: this Codex gives no session id (CODEX_SESSION_ID); connect is not possible from it"
LINUX_START_MISMATCH = (
    "adt connect: this window's start time no longer matches its Claude Code record, "
    "which happens after the system clock changes; restart this Claude Code session, then run adt connect"
)
MACOS_START_MISMATCH = (
    "adt connect: this window's start time no longer matches its Claude Code record; "
    "restart this Claude Code session, then run adt connect"
)
BUSY = "adt connect: another connect is running on this machine; run this again when it has finished"
WRITE_FAILED = "adt connect: the seat record for this window could not be written"
RESTORE_FAILED = "adt connect: the seat record for this window could not be put back; run adt connect again"
NO_MONITOR = ("doorbell: unavailable — this host has no monitor tool; relays reach you "
              "at your turn end and when the operator pastes a pointer")


SEAT_CHANGED_LINES = {
    ('ended', 'done'): "adt connect: this key's seat changed while connecting; that session was ended and this window's seat record is as it was; run adt connect again",
    ('not_established', 'done'): "adt connect: this key's seat changed while connecting; ending that session failed or got no answer, so it may still be signed in; this window's seat record is as it was; run adt connect again",
    ('ended', 'failed'): "adt connect: this key's seat changed while connecting; that session was ended, but the seat record for this window could not be put back; run adt connect again",
    ('not_established', 'failed'): "adt connect: this key's seat changed while connecting; ending that session failed or got no answer, so it may still be signed in, and the seat record for this window could not be put back; run adt connect again",
}

SWITCH_SEAT_CHANGED_LINES = {
    'ended': "adt connect: this key's seat changed while switching; that session was ended, so this window is not connected; run adt connect again",
    'not_established': "adt connect: this key's seat changed while switching; ending that session failed or got no answer, so it may still be signed in; this window is not connected; run adt connect again",
}

STEP5_EXPIRY_LINES = {
    ('ended', 'done'): "adt connect: this window's record could not be written; that session was ended and this window's seat record is as it was; run adt connect again",
    ('not_established', 'done'): "adt connect: this window's record could not be written; ending that session failed or got no answer, so it may still be signed in; this window's seat record is as it was; run adt connect again",
    ('ended', 'failed'): "adt connect: this window's record could not be written; that session was ended, but the seat record for this window could not be put back; run adt connect again",
    ('not_established', 'failed'): "adt connect: this window's record could not be written; ending that session failed or got no answer, so it may still be signed in, and the seat record for this window could not be put back; run adt connect again",
}

SWITCH_STEP5_EXPIRY_LINES = {
    'ended': "adt connect: this window's record could not be written while switching; that session was ended, so this window is not connected; run the same adt connect --switch command again",
    'not_established': "adt connect: this window's record could not be written while switching; ending that session failed or got no answer, so it may still be signed in; this window is not connected; run the same adt connect --switch command again",
}


def _error(line):
    print(line, file=sys.stderr)
    return 1


def _render(value, operation_key):
    if isinstance(value, ApiErrorValue):
        code, out, err = render_client_value(value, operation_key=operation_key)
    else:
        code, out, err = render_client_fault(value, operation_key=operation_key)
    sys.stdout.write(out)
    sys.stderr.write(err)
    return code


def _other_seat(other, seat):
    return _error(
        f"adt connect: this window is signed in as {other}; to sign in as {seat} here, "
        f"run the same command with --switch, which ends {other}'s session in this window"
    )


def _kind(value):
    return value.cause.get("kind") if isinstance(value, ApiErrorValue) else None


def _end(client, credentials, deadline):
    try:
        result = client.call("session.end", {**credentials, "operation_key": str(uuid.uuid4())},
                             deadline=deadline())
    except (EndpointUnavailable, LocalRefusal):
        return "not_established"
    return "ended" if not isinstance(result, ApiErrorValue) and result.get("ended_at") is not None else "not_established"


def _restore(tx):
    try:
        tx.restore()
    except Exception:
        return False
    return True


def _optional_call_deadline(service_end, clock):
    launched = clock.monotonic()
    bound = min(launched + 1.0, service_end - 1.0)
    return bound if bound > launched else None


def _report_no_monitor(client, service_end, clock):
    instance_id = str(uuid.uuid4())
    bound = _optional_call_deadline(service_end, clock)
    if bound is None:
        return True
    try:
        client.call("session.doorbell-state", {
            "state": "unavailable", "reason": "monitor-tool", "instance_id": instance_id,
        }, deadline=bound)
    except EndpointUnavailable as error:
        # An unknown outcome can close the bound connection. Do not retry the report.
        return error.outcome != "unknown"
    except LocalRefusal:
        pass
    return True


def _count_deliverable(client, service_end, clock):
    bound = _optional_call_deadline(service_end, clock)
    if bound is None:
        return None
    try:
        answer = client.call("delivery.list", {"claim": "false", "limit": "1"}, deadline=bound)
    except (EndpointUnavailable, LocalRefusal):
        return None
    if isinstance(answer, ApiErrorValue):
        return None
    return len(answer["rows"]) + int(answer["more"]), _foreign_more(answer)


def _foreign_more(page):
    """Engine's optional Flag: unsettled foreign arrivals remain past this read."""
    value = page.get("foreign_more")
    return value == "true" or value is True


def run_connect(args, environ, *, open_client, home, clock=time):
    without_monitor_tool = getattr(args, "without_monitor_tool", False)
    connect_end = clock.monotonic() + CONNECT_DEADLINE_S
    service_end = connect_end - 2.5

    def deadline():
        launched = clock.monotonic()
        bound = min(launched + 5.0, service_end)
        if bound <= launched:
            raise EndpointUnavailable("not_performed")
        return bound

    host = window.resolve_host(environ)
    session_var = "CODEX_SESSION_ID" if host == "codex" else "CLAUDE_CODE_SESSION_ID"
    host_session_id = environ.get(session_var)
    if not host_session_id:
        return _error(D1 if host == "codex" else "adt connect: this Claude Code gives no session id (CLAUDE_CODE_SESSION_ID); connect is not possible from it")
    identity = window.window_identity(environ, os.getpid(), home=home)
    if isinstance(identity, window.Unresolved) and identity.reason == "start-mismatch":
        return _error(LINUX_START_MISMATCH if identity.system == "linux" else MACOS_START_MISMATCH)
    if not isinstance(identity, window.Window):
        return _error("adt connect: this window could not be identified")
    supplied = args.key
    operation_key = str(uuid.uuid4())
    try:
        os.lstat(supplied)
    except (OSError, ValueError):
        return _error(f"adt connect: no key file at {supplied}; ask your top planner for a new boot file")
    key_path = os.path.abspath(supplied)
    window_committed = False
    try:
        key = api_client.read_key_file(key_path)
        wait = min(seat_record.TRANSACTION_WAIT_S, max(0.0, service_end - clock.monotonic()))
        with seat_record.transaction(host, host_session_id, home=home, wait_s=wait) as tx:
            previous = window_record.read(identity.key, home=home)
            connected = previous is not None and previous.connected
            if connected and not args.switch and os.path.abspath(previous.key_path) != key_path:
                return _other_seat(previous.seat_address, "the seat of this key")
            ready_path = environ.get("ADT_READY_FILE")
            if ready_path is None and previous is not None:
                ready_path = previous.ready_path
            ready = api_client.read_ready_file(ready_path)
            client = open_client(ready, deadline=deadline())
            try:
                identified = client.identify(key, deadline=deadline())
                if isinstance(identified, ApiErrorValue):
                    return _render(identified, operation_key)
                if connected and previous.seat_id != identified["seat_id"] and not args.switch:
                    return _other_seat(previous.seat_address, identified["seat_address"])
                switching = connected and previous.seat_id != identified["seat_id"] and args.switch
                if switching:
                    first_key = api_client.read_key_file(previous.key_path)
                    first_ready = api_client.read_ready_file(previous.ready_path)
                    first = open_client(first_ready, deadline=deadline())
                    try:
                        credentials = dict(key_id=first_key.key_id, key_secret=first_key.key_secret,
                                           session_id=previous.session_id)
                        resumed = first.call("session.resume", credentials, deadline=deadline())
                        if isinstance(resumed, ApiErrorValue):
                            if _kind(resumed) not in {"session_not_current", "seat_stood_down", "key_replaced"}:
                                return _render(resumed, operation_key)
                        elif _end(first, credentials, deadline) != "ended":
                            return _error("adt connect: the first seat's session could not be ended; the seat record is unchanged")
                    finally:
                        first.close()

                # The transaction lock alone does not restore the seat before-image.
                rollback_needed = not switching
                seat_written = False

                def restore_before_image():
                    nonlocal rollback_needed
                    rollback_needed = False
                    return _restore(tx)

                try:
                    tx.write(identified["seat_id"], identified["seat_address"], identified["project_id"])
                    seat_written = True
                    try:
                        answer = client.sign_in(key, host, host_session_id, operation_key, deadline=deadline())
                    except (EndpointUnavailable, LocalRefusal) as error:
                        if switching:
                            _error("adt connect: this window is not connected")
                        elif not restore_before_image():
                            return _error(RESTORE_FAILED)
                        return _render(error, operation_key)
                    if isinstance(answer, ApiErrorValue):
                        if switching:
                            _error("adt connect: this window is not connected")
                        elif not restore_before_image():
                            return _error(RESTORE_FAILED)
                        elif (answer.code == "E_API_CONFLICT" and answer.cls == "conflict"
                              and _kind(answer) == "session_open_on_other_seat"
                              and isinstance(answer.cause.get("other_seat"), str)
                              and isinstance(answer.cause.get("other_project"), str)):
                            return _other_seat(answer.cause["other_seat"], identified["seat_address"])
                        return _render(answer, operation_key)

                    if answer.get("session_state") == "ended":
                        if not switching and not restore_before_image():
                            return _error(RESTORE_FAILED)
                        return _error("adt connect: this window is not connected")

                    report_connection_usable = True

                    def compensate(normal, switched):
                        nonlocal rollback_needed
                        credentials = dict(key_id=key.key_id, key_secret=key.key_secret,
                                           session_id=answer["session_id"])
                        recovery = None
                        try:
                            bound = deadline()
                            ending = client
                            if not report_connection_usable:
                                recovery = open_client(ready, deadline=bound)
                                resumed = recovery.call("session.resume", credentials, deadline=bound)
                                if isinstance(resumed, ApiErrorValue):
                                    raise EndpointUnavailable("not_performed")
                                ending = recovery
                            if switching:
                                return _error(switched[_end(ending, credentials, lambda: bound)])
                            outcome = end_and_restore(ending, key, answer, tx, operation_key=str(uuid.uuid4()),
                                                      deadline=bound)
                            rollback_needed = False
                        except (EndpointUnavailable, LocalRefusal):
                            if switching:
                                return _error(switched["not_established"])
                            restored = restore_before_image()
                            outcome = ("not_established", "done" if restored else "failed")
                        finally:
                            if recovery is not None:
                                recovery.close()
                        return _error(normal[outcome])

                    if not identity_matches(identified, answer):
                        return compensate(SEAT_CHANGED_LINES, SWITCH_SEAT_CHANGED_LINES)
                    if without_monitor_tool:
                        report_connection_usable = _report_no_monitor(client, service_end, clock)
                    try:
                        lock_end = service_end
                        if clock is not time:
                            lock_end = time.monotonic() + (service_end - clock.monotonic())
                        with store_lock.held(store_lock.WINDOWS, home=home, deadline=lock_end):
                            window_record.write(window_record.WindowRecord(
                                identity.key, host, host_session_id, identified["seat_id"],
                                identified["seat_address"], identified["project_id"], key_path,
                                answer["session_id"], int(answer["generation"]), ready.path, True,
                                int(clock.time() * 1000),
                            ), home=home)
                            window_committed = True
                            rollback_needed = False
                    except (store_lock.StoreLockBusy, OSError, ValueError):
                        if not window_committed:
                            return compensate(STEP5_EXPIRY_LINES, SWITCH_STEP5_EXPIRY_LINES)
                except Exception:
                    if not window_committed:
                        restored = not rollback_needed or restore_before_image()
                        if not seat_written:
                            return _error(WRITE_FAILED)
                        if not restored:
                            return _error(RESTORE_FAILED)
                        if switching:
                            return _error("adt connect: this window is not connected")
                        return _error(WRITE_FAILED)
            finally:
                if not window_committed:
                    client.close()
    except Exception as error:
        if not window_committed:
            if isinstance(error, seat_record.SeatRecordBusy):
                return _error(BUSY)
            if isinstance(error, (LocalRefusal, EndpointUnavailable)):
                return _render(error, operation_key)
            if isinstance(error, (OSError, ValueError, seat_record.SeatRecordUnreadable)):
                return _error(WRITE_FAILED)
            raise

    # Count only on the original bound connection. Post-commit work cannot change the result.
    count = None
    if report_connection_usable:
        try:
            count = _count_deliverable(client, service_end, clock)
        except Exception:
            pass
    try:
        share = min(2.0, connect_end - 0.5 - clock.monotonic())
        if share > 0:
            def open_record(*, deadline):
                return open_client(ready, deadline=deadline)

            pending_ends.drain_share(ready_path=ready.path, home=home, share_s=share,
                                     clock=clock, open_record=open_record)
    except Exception:
        pass
    finally:
        try:
            client.close()
        except Exception:
            pass
    seat, project = identified["seat_address"], identified["project_id"]
    if count is None:
        count_cell = "deliverable now unknown"
    elif count[1]:
        count_cell = f"at least {count[0]} deliverable now"
    else:
        count_cell = f"{count[0]} deliverable now"
    doorbell_cell = "doorbell unavailable" if without_monitor_tool else "doorbell starts with the host's monitor"
    print(f"connected as {seat} in {project}: {count_cell}; {doorbell_cell}")
    if without_monitor_tool:
        print(NO_MONITOR)
    return 0


def delivery_session_matches(record, resumed):
    return (resumed["session_id"] == record.session_id and str(resumed["generation"]) == str(record.generation)
            and resumed["seat_id"] == record.seat_id and resumed["project_id"] == record.project_id)


def acknowledge_delivery(client, args, *, deadline, reconnect, clock):
    """Retry once within the caller's budget, without reprinting or claiming again."""
    try:
        # Leave space to attempt recovery if the first call doesn't answer.
        result = client.call("delivery.acknowledge", args, deadline=min(deadline(), clock.monotonic() + 1.0))
    except EndpointUnavailable:
        # A timed-out ApiClient closes its stream; resume the same holder's session
        # on a fresh one. The claim is tied to session, generation and holder, not socket.
        client = reconnect(deadline())
    else:
        if _kind(result) != "runtime_not_ready":
            return result
    return client.call("delivery.acknowledge", args, deadline=deadline())


def run_list(args, environ, *, open_client, home, clock=time):
    end = clock.monotonic() + CONNECT_DEADLINE_S
    def deadline():
        now = clock.monotonic()
        if now >= end:
            raise EndpointUnavailable("not_performed")
        return min(now + 5.0, end)

    if args.switch:
        return _error("adt connect: --switch requires --key")
    host = window.resolve_host(environ)
    session = environ.get("CODEX_SESSION_ID" if host == "codex" else "CLAUDE_CODE_SESSION_ID")
    identity = window.window_identity(environ, os.getpid(), home=home)
    try:
        record = window_record.read(identity.key, home=home) if isinstance(identity, window.Window) else None
    except (OSError, ValueError):
        record = None
    if not record or not record.connected or record.host != host or record.host_session_id != session:
        return _error("adt connect: this window is not connected; run adt connect --key PATH")

    client = None
    try:
        ready = api_client.read_ready_file(record.ready_path)
        key = api_client.read_key_file(record.key_path)
        credentials = {"key_id": key.key_id, "key_secret": key.key_secret, "session_id": record.session_id}
        def reconnect(bound):
            nonlocal client
            client.close()
            client = open_client(ready, deadline=bound)
            resumed = client.call("session.resume", credentials, deadline=bound)
            if isinstance(resumed, ApiErrorValue) or not delivery_session_matches(record, resumed):
                raise EndpointUnavailable("unknown")
            return client

        client = open_client(ready, deadline=deadline())
        resumed = client.call("session.resume", credentials, deadline=deadline())
        if isinstance(resumed, ApiErrorValue):
            return _render(resumed, None)
        if not delivery_session_matches(record, resumed):
            return _error("adt connect: this window's session changed; run adt connect --key PATH")
        holder = uuid.uuid4().hex
        page_args = {"claim": "true", "holder_id": holder, "holder_kind": "list"}
        while True:
            page = client.call("delivery.list", page_args, deadline=deadline())
            if isinstance(page, ApiErrorValue):
                return _render(page, None)
            advanced = False
            for row in page["rows"]:
                print(arrival_line(row), flush=True)
                result = acknowledge_delivery(client, {"relay_id": row["relay_id"], "holder_id": holder},
                                              deadline=deadline, reconnect=reconnect, clock=clock)
                if isinstance(result, ApiErrorValue):
                    if _kind(result) not in ("claim_not_held", "not_a_recipient"):
                        return _render(result, None)
                else:
                    advanced = True
            if not advanced or (int(page["more"]) == 0 and not _foreign_more(page)):
                break
        share = min(2.0, end - 0.5 - clock.monotonic())
        if share > 0:
            pending_ends.drain_share(ready_path=ready.path, home=home, share_s=share, clock=clock,
                                     open_record=lambda *, deadline: open_client(ready, deadline=deadline))
    except (EndpointUnavailable, LocalRefusal) as error:
        return _render(error, None)
    except OSError:
        # A failed stdout write must never acknowledge the unprinted row.
        return 1
    finally:
        if client is not None:
            client.close()
    return 0


def _command(args):
    if args.list and args.without_monitor_tool:
        return _error("adt connect: --without-monitor-tool requires --key")
    run = run_list if args.list else run_connect
    return run(args, os.environ, open_client=ApiClient.open, home=Path.home())


def _build(commands):
    parser = commands.add_parser("connect")
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--key")
    choice.add_argument("--list", action="store_true")
    parser.add_argument("--switch", action="store_true")
    parser.add_argument("--without-monitor-tool", action="store_true")
    parser.set_defaults(handler=_command)


CONNECT_GROUP = CommandGroup("connect", _build)
