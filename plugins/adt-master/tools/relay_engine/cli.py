"""Relay-engine command entry points."""

import argparse
import base64
from collections import deque
from datetime import datetime, timezone
import errno
import fcntl
import json
import os
from pathlib import Path
import stat
import sys
import time
import traceback

from relay_engine import client, daemon, errors, header, migrate, rules, strings, version
from relay_engine.ledger import open_ledger
from relay_engine.paths import Root


def _cmd_explain(args):
    if args.code not in errors.ERRORS:
        strings.emit("stderr", "usage-error")
        return 2
    explanation, remedy = errors.explain_for(args.code)
    strings.emit("stdout", "explain-heading", code=args.code)
    strings.emit("stdout", "explain-cause", cause=explanation)
    strings.emit("stdout", "explain-remedy", remedy=remedy)
    return 0


def _cmd_reference(_args):
    for line in header.render_reference().split("\n"):
        strings.emit("stdout", "reference-line", line=line)
    return 0


def _command_root(args, fresh=False):
    if fresh:
        return os.path.realpath(os.path.abspath(args.root or os.getcwd()))
    if args.root is not None:
        try:
            root_name = client.discover_root(args.root)
        except (OSError, ValueError) as exc:  # client.discover_root is platform's
            raise errors.error_for(
                "E-ROOT-NOT-FOUND", directory=_shown_path(args.root, resolve=True),
                reason=_root_failure(exc)) from exc
    else:
        try:
            root_name = client.discover_root()
        except FileNotFoundError as exc:
            raise errors.error_for("E-NO-ROOT", directory=os.path.realpath(os.getcwd())) from exc
        if not Path(root_name, ".engine/ledger.db").is_file():
            raise errors.error_for("E-NO-ROOT", variant="unstarted", directory=root_name)
    args._diagnostic_root = root_name
    return root_name


def _cmd_daemon_start(args):
    root = _command_root(args, fresh=True)
    commissioning_record = (None if args.commissioned_by is None else
                            _read_regular(args.commissioned_by, follow=False))
    if not daemon.launch(root, socket_override=args.socket,
                         timeout=args.timeout, top_seat=args.seat,
                         top_role=args.role, top_dispatch=args.dispatch,
                         run_id=args.run_id,
                         commissioning_record=commissioning_record):
        strings.emit("stderr", "daemon-start-failed")
        return 1
    return 0


def _cmd_daemon_stop(args):
    root_name = _command_root(args)
    client.request(root_name, "daemon.stop", {}, timeout=args.timeout)
    deadline = time.monotonic() + args.timeout
    with Root(root_name) as root:
        while True:
            try:
                lease = daemon.acquire_lease(root)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("daemon stop barrier timed out")
                time.sleep(0.01)
            else:
                lease.close()
                break
    return 0


def _cmd_submit(args):
    result = client.submit(
        _command_root(args), args.draft, args.key,
        admits_against=args.admits_against, timeout=args.timeout)
    strings.emit("stdout", "command-result",
                 result=strings.machine_result(result))
    return 0


def _cmd_status(args):
    result = client.request(_command_root(args), "status", {},
                            timeout=args.timeout)
    strings.emit("stdout", "command-result",
                 result=strings.machine_result(result))
    return 0


def _cmd_version(_args):
    tools_dir = Path(sys.argv[0]).resolve().parent
    result = {
        "install": os.fspath(tools_dir),
        "kit": version.KIT_VERSION,
    }
    try:
        result["fingerprint"] = version.fingerprint(tools_dir)
    except version.FingerprintError as error:
        result["fingerprint_error"] = str(error)
        strings.emit("stdout", "version-result",
                     result=strings.machine_result(result))
        return 1
    strings.emit("stdout", "version-result",
                 result=strings.machine_result(result))
    return 0


def _emit_result(result):
    strings.emit("stdout", "command-result",
                 result=strings.machine_result(result))
    return 0


def _cmd_seat_register(args):
    if args.address.lower().endswith("-engine-notice.planner"):
        strings.emit("stderr", "notice-name-caution")
    return _emit_result(client.seat_register(
        _command_root(args), args.address, args.role, args.dispatch,
        replace=args.seat_command == "replace", timeout=args.timeout))


def _cmd_seat_declare(args):
    if args.from_file:
        if args.address is not None or args.role is not None:
            raise errors.error_for("E-HEADER", field="ADDRESS")
        data = _read_regular(args.from_file, follow=True)
        try:
            lines = data.decode("utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise _file_missing(args.from_file, "not UTF-8 text") from exc
        entries = [line.split(maxsplit=1) for line in lines if line.strip()]
        if any(len(entry) != 2 for entry in entries):
            raise errors.error_for("E-HEADER", field="ROLE")
    else:
        if args.address is None or args.role is None:
            raise errors.error_for("E-HEADER", field="ADDRESS")
        entries = [[args.address, args.role]]
    root_name = _command_root(args)
    with Root(root_name) as root:
        key = client._relative(root, args.key)
        tag = client._open_required(root, key, "key").decode("utf-8").strip()
    result = client.request(root_name, "seat.declare", {"entries": entries, "tag": tag}, timeout=args.timeout)
    if any(entry[0].lower().endswith("-engine-notice.planner") for entry in entries):
        strings.emit("stderr", "notice-name-caution")
    return _emit_result(result)


def _cmd_seat_stand_down(args):
    return _emit_result(client.seat_stand_down(
        _command_root(args), args.address, timeout=args.timeout))


def _cmd_seat_show(args):
    return _emit_result(client.seat_show(
        _command_root(args), args.address, timeout=args.timeout))


def _cmd_roster(args):
    return _emit_result(client.request(
        _command_root(args), "roster", {}, timeout=args.timeout))


def _shown_path(path, resolve=False):
    """The argument as an absolute path for a message (resolved for a root,
    as typed for a file, so a symlink shows as itself), or an
    unrecognized-input stand-in."""
    try:
        shown = os.path.abspath(path)
        if resolve:
            shown = os.path.realpath(shown)
    except (OSError, ValueError):
        shown = None
    if isinstance(shown, str) and strings._is_show_absolute(shown):
        return shown
    return errors._rejected_identity(os.fspath(path))


def _errno_text(exc, nofollow=False):
    if nofollow and exc.errno == errno.ELOOP:
        return "a symlink"
    known = {errno.ENOENT: "no such file", errno.EISDIR: "a directory",
             errno.EACCES: "permission denied", errno.EPERM: "permission denied"}
    if exc.errno in known:
        return known[exc.errno]
    return (exc.strerror or "cannot be opened").lower()


def _root_failure(exc):
    if isinstance(exc, ValueError):
        return "the path holds a NUL character"
    if isinstance(exc, FileNotFoundError) and exc.errno is None:
        return "no directory at or above it holds .engine/"  # the walk reached /
    if exc.errno == errno.ENOENT:
        return "no such directory"
    return _errno_text(exc)


def _file_missing(path, reason):
    return errors.error_for("E-FILE-MISSING", path=_shown_path(path), reason=reason)


def _read_regular(path, follow):
    """The bytes of a regular file.  The open never waits (a FIFO is refused
    at once) and never follows a final symlink unless follow is set."""
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | (0 if follow else os.O_NOFOLLOW)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise _file_missing(path, _errno_text(exc, nofollow=not follow)) from exc
    except ValueError as exc:
        raise _file_missing(path, "the path holds a NUL character") from exc
    try:
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            raise _file_missing(path, "a directory")
        if stat.S_ISFIFO(info.st_mode):
            raise _file_missing(path, "a FIFO")
        if not stat.S_ISREG(info.st_mode):
            raise _file_missing(path, "not a regular file")
        fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) & ~os.O_NONBLOCK)
        chunks = []
        while True:
            try:
                chunk = os.read(fd, 1 << 16)
            except OSError as exc:
                raise _file_missing(path, _errno_text(exc)) from exc
            if not chunk:
                break
            chunks.append(chunk)
        data = b"".join(chunks)
        if len(data) != info.st_size:
            raise _file_missing(path, "changed while being read")
        return data
    finally:
        os.close(fd)


def _cmd_commission(args):
    return _emit_result(client.commission_run(
        _command_root(args), args.dispatch_relay_path, args.child_run,
        timeout=args.timeout))


def _cmd_adopt_commission(args):
    return _emit_result(client.adopt_commission(
        _command_root(args), _read_regular(args.record, follow=False),
        timeout=args.timeout))


def _cmd_export_ruling(args):
    return _emit_result(client.export_ruling(
        _command_root(args), args.ruling_path, args.for_child,
        timeout=args.timeout))


def _cmd_adopt_ruling(args):
    return _emit_result(client.adopt_ruling(
        _command_root(args), _read_regular(args.bundle, follow=False),
        timeout=args.timeout))


def _cmd_lint(args):
    if not args.paths and args.relay_root is None and args.index is None:
        strings.emit("stderr", "usage-error")
        return 2
    results = {}
    if args.relay_root is not None:
        relay_root = Path(args.relay_root)
        record_context, context_mode = _lint_record_context(relay_root)
        projection_digests = _index_projection_digests(relay_root)
        result = rules.lint_relay_root(
            relay_root, template_mode=args.templates, engine_root=True,
            projection_digests=projection_digests,
            record_context=record_context, context_mode=context_mode,
            history_audit=args.history_audit)
        results[args.relay_root] = {
            "errors": result.errors, "warnings": result.warnings}
    if args.index is not None:
        result = rules.lint_relay_index(
            Path(args.index), audit=args.index_audit)
        results[args.index] = {
            "errors": result.errors, "warnings": result.warnings}
    for name in args.paths:
        result = rules.lint_file(
            Path(name), template_mode=args.templates,
            freshness=not args.no_freshness,
            max_drift_minutes=args.max_drift_minutes,
            artifact_root=Path(args.relay_root) if args.relay_root is not None else None)
        results[name] = {"errors": result.errors,
                         "warnings": result.warnings}
    _emit_result(results)
    return 1 if any(value["errors"] for value in results.values()) else 0


def _lint_record_context(root: Path):
    try:
        return client.lint_context(os.fspath(root)), "daemon"
    except (client.RemoteError, errors.EngineError, daemon.WireFault) as exc:
        if (not isinstance(exc, daemon.WireFault) and
                exc.code == "E-VERSION-MISMATCH"):
            raise
    except (TimeoutError, ValueError):
        pass
    context = daemon.read_lint_context(os.fspath(root))
    if context is None:
        return None, None
    return context, "read-only record"


def _index_projection_digests(root: Path) -> dict[Path, str]:
    try:
        status = client.request(os.fspath(root), "status", {})
    except (client.RemoteError, errors.EngineError) as exc:
        if exc.code == "E-VERSION-MISMATCH":
            raise
        return {}
    except Exception:
        return {}
    if not isinstance(status, dict) or status.get("epoch") != "active":
        return {}
    events = status.get("projection_events")
    if not isinstance(events, list) or not all(
            isinstance(event, dict) for event in events):
        return {}
    index_events = [event for event in events
                    if event.get("target") == "index"]
    if not index_events:
        return {}
    latest = index_events[-1]
    if latest.get("event") not in {"rendered", "repaired"} or \
            latest.get("path") != "INDEX.md":
        return {}
    digest = latest.get("digest")
    return {root / "INDEX.md": digest} if isinstance(digest, str) else {}


def _cmd_authority_check(args):
    result = client.request(_command_root(args), "authority.check",
                            {"relay": args.relay, "seat": args.seat, "action": args.action},
                            timeout=args.timeout)
    _emit_result(result)
    if "authority.could-not-evaluate" in result["reasons"]:
        return 2
    return 0 if result["allowed"] else 1


def cmd_show(args):
    root_name = None
    try:
        root_name = _command_root(args)
        result = client.request(
            root_name, "show",
            {"target": args.target, "body": args.body}, timeout=args.timeout)
    except (errors.EngineError, client.RemoteError) as exc:
        if exc.code != "E-NO-ROOT" and not (
                isinstance(exc, client.RemoteError) and exc.code == "E-PATH-ESCAPE"):
            raise
        _report_command_error(exc)
        try:
            target = Path(args.target).resolve()
        except (OSError, ValueError, RuntimeError):
            return 1
        try:
            if target.is_file():
                if args.root is not None:
                    try:
                        hint_root = Path(root_name or args.root).resolve()
                    except RuntimeError:
                        return 1
                else:
                    hint_root = next((parent for parent in target.parents
                                      if (parent / ".engine/ledger.db").is_file()), None)
                if hint_root is not None:
                    relative = target.relative_to(hint_root).as_posix()
                    if relative != args.target:
                        strings.emit("stderr", "show-root-hint", path=str(target),
                                     root=str(hint_root), rel=relative)
        except (OSError, ValueError):
            pass
        return 1
    if args.body:
        body = base64.b64decode(result.pop("body_b64"), validate=True)
        strings.emit_verbatim(sys.stdout.buffer, body)
        return 0
    return _emit_result(result)


def _cmd_operation(args):
    return _emit_result(client.request(
        _command_root(args), args.command, {}, timeout=args.timeout))


def _cmd_migrate(args):
    root_name = _command_root(args)
    if args.migrate_command == "check":
        return _emit_result(client.request(
            root_name, "migrate.check", {}, timeout=args.timeout))
    with Root(root_name) as root, daemon.acquire_lease(root) as lease:
        ledger = open_ledger(lease.engine_dirfd)
        try:
            if args.migrate_command == "cutover":
                result = migrate.cutover(ledger, root, args.receipt)
            else:
                result = migrate.rollback(ledger, root, args.archive)
        finally:
            ledger.close()
    return _emit_result(result)


def _root_option(parser):
    parser.add_argument("--root")


def _timeout_option(parser):
    parser.add_argument("--timeout", type=float, default=10.0)


def build_parser():
    parser = argparse.ArgumentParser(prog="relay")
    commands = parser.add_subparsers(dest="command", required=True)

    explain = commands.add_parser("explain")
    explain.add_argument("code")
    explain.set_defaults(handler=_cmd_explain)

    reference = commands.add_parser("reference")
    reference.set_defaults(handler=_cmd_reference)

    daemon_command = commands.add_parser("daemon")
    daemon_commands = daemon_command.add_subparsers(
        dest="daemon_command", required=True)
    daemon_start = daemon_commands.add_parser("start")
    _root_option(daemon_start)
    _timeout_option(daemon_start)
    daemon_start.add_argument("--socket")
    daemon_start.add_argument("--seat")
    daemon_start.add_argument("--role", default="Orchestrator Planner")
    daemon_start.add_argument("--dispatch")
    daemon_start.add_argument("--run-id")
    daemon_start.add_argument("--commissioned-by")
    daemon_start.set_defaults(handler=_cmd_daemon_start)
    daemon_stop = daemon_commands.add_parser("stop")
    _root_option(daemon_stop)
    _timeout_option(daemon_stop)
    daemon_stop.set_defaults(handler=_cmd_daemon_stop)

    submit = commands.add_parser("submit")
    submit.add_argument("draft")
    _root_option(submit)
    _timeout_option(submit)
    submit.add_argument("--key")
    submit.add_argument("--admits-against")
    submit.set_defaults(handler=_cmd_submit)

    status = commands.add_parser("status")
    _root_option(status)
    _timeout_option(status)
    status.set_defaults(handler=_cmd_status)

    version_command = commands.add_parser("version")
    version_command.set_defaults(handler=_cmd_version)

    seat = commands.add_parser("seat")
    seat_commands = seat.add_subparsers(dest="seat_command", required=True)
    for name in ("register", "replace"):
        command = seat_commands.add_parser(name)
        command.add_argument("address")
        command.add_argument("--role", required=True)
        command.add_argument("--dispatch")
        _root_option(command)
        _timeout_option(command)
        command.set_defaults(handler=_cmd_seat_register)
    declare = seat_commands.add_parser("declare")
    declare.add_argument("address", nargs="?")
    declare.add_argument("--role")
    declare.add_argument("--from-file")
    declare.add_argument("--key", required=True)
    _root_option(declare)
    _timeout_option(declare)
    declare.set_defaults(handler=_cmd_seat_declare)
    stand_down = seat_commands.add_parser("stand-down")
    stand_down.add_argument("address")
    _root_option(stand_down)
    _timeout_option(stand_down)
    stand_down.set_defaults(handler=_cmd_seat_stand_down)
    show = seat_commands.add_parser("show")
    show.add_argument("address")
    _root_option(show)
    _timeout_option(show)
    show.set_defaults(handler=_cmd_seat_show)

    roster = commands.add_parser("roster")
    _root_option(roster)
    _timeout_option(roster)
    roster.set_defaults(handler=_cmd_roster)

    commission_command = commands.add_parser("commission")
    commission_command.add_argument("dispatch_relay_path")
    commission_command.add_argument("--child-run", required=True)
    _root_option(commission_command)
    _timeout_option(commission_command)
    commission_command.set_defaults(handler=_cmd_commission)

    adopt_commission = commands.add_parser("adopt-commission")
    adopt_commission.add_argument("record")
    _root_option(adopt_commission)
    _timeout_option(adopt_commission)
    adopt_commission.set_defaults(handler=_cmd_adopt_commission)

    export_ruling = commands.add_parser("export-ruling")
    export_ruling.add_argument("ruling_path")
    export_ruling.add_argument("--for-child", required=True)
    _root_option(export_ruling)
    _timeout_option(export_ruling)
    export_ruling.set_defaults(handler=_cmd_export_ruling)

    adopt_ruling = commands.add_parser("adopt-ruling")
    adopt_ruling.add_argument("bundle")
    _root_option(adopt_ruling)
    _timeout_option(adopt_ruling)
    adopt_ruling.set_defaults(handler=_cmd_adopt_ruling)

    lint = commands.add_parser("lint")
    lint.add_argument("paths", nargs="*")
    lint.add_argument("--relay-root")
    lint.add_argument("--index")
    lint.add_argument("--templates", action="store_true")
    lint.add_argument("--index-audit", action="store_true")
    lint.add_argument("--history-audit", action="store_true")
    lint.add_argument("--no-freshness", action="store_true")
    lint.add_argument("--max-drift-minutes", type=int,
                      default=rules.DEFAULT_MAX_DRIFT_MINUTES)
    lint.set_defaults(handler=_cmd_lint)

    authority = commands.add_parser("authority")
    authority_commands = authority.add_subparsers(dest="authority_command", required=True)
    authority_check = authority_commands.add_parser("check")
    authority_check.add_argument("relay")
    authority_check.add_argument("--seat", required=True)
    authority_check.add_argument("--action", choices=("implement", "merge"), required=True)
    _root_option(authority_check)
    _timeout_option(authority_check)
    authority_check.set_defaults(handler=_cmd_authority_check)

    show = commands.add_parser("show")
    show.add_argument("target")
    show.add_argument("--body", action="store_true")
    _root_option(show)
    _timeout_option(show)
    show.set_defaults(handler=cmd_show)

    for name in ("render", "verify", "reconcile"):
        operation = commands.add_parser(name)
        _root_option(operation)
        _timeout_option(operation)
        operation.set_defaults(handler=_cmd_operation)
    migrate_command = commands.add_parser("migrate")
    migrate_commands = migrate_command.add_subparsers(
        dest="migrate_command", required=True)
    migrate_check = migrate_commands.add_parser("check")
    _root_option(migrate_check)
    _timeout_option(migrate_check)
    migrate_check.set_defaults(handler=_cmd_migrate)
    migrate_cutover = migrate_commands.add_parser("cutover")
    migrate_cutover.add_argument("receipt")
    _root_option(migrate_cutover)
    _timeout_option(migrate_cutover)
    migrate_cutover.set_defaults(handler=_cmd_migrate)
    migrate_rollback = migrate_commands.add_parser("rollback")
    migrate_rollback.add_argument("archive")
    _root_option(migrate_rollback)
    _timeout_option(migrate_rollback)
    migrate_rollback.set_defaults(handler=_cmd_migrate)
    return parser


def _report_command_error(exc):
    if isinstance(exc, client.RemoteError) and exc.rejected is not None:
        strings.emit("stderr", "unexpected-error")
        strings.emit(
            "stderr", "rejected-value",
            digest=exc.rejected.digest, length=exc.rejected.length)
        return
    strings.emit("stderr", "explain-heading", code=exc.code)
    strings.emit("stderr", "explain-cause", cause=exc.cause)
    strings.emit("stderr", "explain-remedy", remedy=exc.remedy)


_DIAGNOSTIC_NAME = "client-diagnostics.log"
_DIAGNOSTIC_SOURCE = Path(__file__).resolve().parents[2]
_DIAGNOSTIC_RECORD_CAP = 2048
_DIAGNOSTIC_LOG_CAP = 65536


def _diagnostic_line(command, kind, exc):
    frames = deque(maxlen=20)
    for frame, line in traceback.walk_tb(exc.__traceback__):
        code = frame.f_code
        path = Path(code.co_filename)
        if not path.is_relative_to(_DIAGNOSTIC_SOURCE):
            continue
        relative = path.relative_to(_DIAGNOSTIC_SOURCE)
        if ".." not in relative.parts:
            frames.append({"file": relative.as_posix(), "line": line,
                           "function": code.co_name})
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "command": command,
        "exception": kind,
        "frames": [],
    }
    while True:
        record["frames"] = list(frames)
        line = (json.dumps(record, ensure_ascii=True, separators=(",", ":")) +
                "\n").encode("ascii")
        if len(line) <= _DIAGNOSTIC_RECORD_CAP:
            return line
        frames.popleft()


def _append_diagnostic(root_name, line):
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(root_name, directory_flags)
    try:
        engine_fd = os.open(".engine", directory_flags, dir_fd=root_fd)
        try:
            fd = os.open(_DIAGNOSTIC_NAME,
                         os.O_WRONLY | os.O_APPEND | os.O_NONBLOCK |
                         os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=engine_fd)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                        stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
                    return "not-kept"
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if os.fstat(fd).st_size + len(line) > _DIAGNOSTIC_LOG_CAP:
                    return "full"
                return "kept" if os.write(fd, line) == len(line) else "not-kept"
            finally:
                os.close(fd)
        finally:
            os.close(engine_fd)
    finally:
        os.close(root_fd)


def _record_client_diagnostic(parsed, exc):
    root_name = getattr(parsed, "_diagnostic_root", None)
    if root_name is None:
        return
    outcome = "not-kept"
    try:
        kind = f"{type(exc).__module__}.{type(exc).__qualname__}"[:128]
        if not strings._is_show_text(kind):
            kind = ascii(kind)[:128]
        path = str(Path(root_name, ".engine", _DIAGNOSTIC_NAME))
        if not strings._is_show_absolute(path):
            path = errors._rejected_identity(os.fsencode(path))
        line = _diagnostic_line(parsed.command, kind, exc)
        outcome = _append_diagnostic(root_name, line)
    except Exception:
        # Diagnostic failures cannot change the command's error or exit code.
        pass
    try:
        if outcome == "kept":
            strings.emit("stderr", "client-diagnostic-kept", kind=kind, path=path)
        elif outcome == "full":
            strings.emit("stderr", "client-diagnostic-full", path=path)
        else:
            strings.emit("stderr", "client-diagnostic-not-kept")
    except (OSError, ValueError):
        pass


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    parsed = None
    try:
        parsed = build_parser().parse_args(args)
        return parsed.handler(parsed)
    except (client.RemoteError, errors.EngineError) as exc:
        _report_command_error(exc)
        if exc.code == "E-REQUEST-NOT-SENT":
            return 3
        if exc.code == "E-REQUEST-UNANSWERED":
            if isinstance(exc, client.RemoteError) and exc.unreadable_reply:
                _record_client_diagnostic(parsed, exc.__cause__)
            return 4
        return 1
    except SystemExit as exc:
        return int(exc.code)
    except BaseException as exc:
        strings.report_diagnostic(exc)
        strings.emit("stderr", "unexpected-error")
        _record_client_diagnostic(parsed, exc)
        return 1
