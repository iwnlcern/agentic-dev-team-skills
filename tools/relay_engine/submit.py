"""v3 submit pipeline (DD-v3-engine § 4, § 5, § 6, § 8, E-OP2; plan Task 4, erratum 1).

Order: size and header (``header.parse``) -> addresses through the
``Directory`` -> ``PARENT`` membership -> references resolved and digested,
all before the write lock (relays are append-only, so nothing resolved here
can vanish) -> then one write transaction: ``FIXES`` and ``RESOLVE`` rules in
header line order -> id, handle and time -> bundle (roots open or join one,
children inherit) -> rows, with the sender's activity.
A refused submit writes exactly one ``refusals`` row and nothing else; an
engine fault writes nothing.  No rule reads the body.
"""

from collections.abc import Mapping, Sequence
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, replace
import hashlib
import os
from pathlib import Path
import re
import secrets
import sqlite3
from typing import TYPE_CHECKING, Callable, ContextManager, Protocol

from relay_engine import account_paths, addresses, approvals
from relay_engine.api_principals import OperatorPrincipal
from relay_engine import errors
from relay_engine import header
from relay_engine import jcs
from relay_engine import refs
from relay_engine import schema

if TYPE_CHECKING:
    from relay_engine.api_submit import AdmissionAttempt
    from relay_engine.stamps import Stamp

SNAPSHOT_KINDS = frozenset({"DESIGN", "PLAN"})
SNAPSHOT_BYTES_MAX = 1 << 20

SYSTEM = "system"  # the reserved sender of engine-written relays
ORCHESTRATOR_ROLE = "orchestrator-planner"
OPERATOR_SEAT_ID = "operator"  # J2's machine-wide special: one queue, no team seat


def party_columns(party):
    """(seat id, special) for one party: a seat id, or a special name (planner Q1's arcs)."""
    return (None, party) if party in schema.SPECIALS else (party, None)


def party_sql(prefix=""):
    """The SQL that reads an arc back as one party string."""
    return "coalesce(%sseat_id, %sspecial)" % (prefix, prefix)


@dataclass(frozen=True)
class SeatRef:
    seat_id: str
    address: str
    role: str
    team_instance_id: str
    project_id: str


class Directory(Protocol):
    def resolve(self, address: str, sender: SeatRef) -> SeatRef:
        """The seat an address names for this sender; raise
        header.AddressRefused with a reason when there is none."""

    def checkout(self, repo: str) -> Path | None:
        """The checkout a Git reference's <repo> names, or None."""

    def has_repository(self, repo: str) -> bool:
        """Whether this project has a repository of that name."""


@dataclass(frozen=True)
class GitState:
    repository_id: str | None
    head_commit: str | None
    branch: str | None
    dirty_paths: int
    porcelain_sha256: str


_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


def _check_git_state(state):
    """A caller error is a ValueError here, never a raw IntegrityError at the
    write (PR-3 fold S6, as O5 rules for other caller errors)."""
    if state is None:
        return
    if not isinstance(state, GitState):
        raise ValueError("git_state is a GitState or None")
    if not (isinstance(state.porcelain_sha256, str) and _SHA256.fullmatch(state.porcelain_sha256)):
        raise ValueError("git_state.porcelain_sha256 is 64 lowercase hex digits")
    count = state.dirty_paths
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError("git_state.dirty_paths is a count")
    if state.repository_id is None:
        if (state.head_commit, state.branch, count) != (None, None, 0):
            raise ValueError("a git_state with no repository has no head, branch or dirty paths")
        return
    if not (isinstance(state.repository_id, str) and state.repository_id):
        raise ValueError("git_state.repository_id is a non-empty string or None")
    if state.head_commit is not None and not (isinstance(state.head_commit, str)
                                              and _OBJECT_ID.fullmatch(state.head_commit)):
        raise ValueError("git_state.head_commit is a full lowercase object id or None")
    if state.branch is not None and not (isinstance(state.branch, str) and state.branch):
        raise ValueError("git_state.branch is a non-empty string or None")


# Only Authority's tables may be named as hook-writable (slice 2a D1).
HOOK_WRITE_OWNERS = frozenset({"authority"})

_UNAVAILABLE_REASONS = frozenset({"missing", "corrupt", "unsupported-codec"})


class EvidenceUnavailable(Exception):
    """A store knows an object but cannot return its bytes; reason says why."""

    def __init__(self, reason):
        if not isinstance(reason, str) or reason not in _UNAVAILABLE_REASONS:
            raise ValueError("EvidenceUnavailable reason is missing, corrupt or unsupported-codec")
        super().__init__(reason)
        self.reason = reason


class EvidenceStore(Protocol):
    """Platform's content-addressed evidence store (DD § 17, amendment5)."""

    def put(self, data: bytes) -> str:
        """Keep bytes under their sha256 and return that key."""

    def get(self, sha256: str) -> bytes:
        """Return the bytes retained under sha256.

        Raise KeyError for an object the store never held, and
        EvidenceUnavailable for a known object it cannot return."""

    def captured_by(self, sha256: str) -> str | None:
        """Return host-observed, seat-supplied, or None for an absent record."""


def _validate_read_denials(denied):
    if not isinstance(denied, frozenset):
        raise ValueError("read denials are a frozenset of declared table names")
    if any(not isinstance(table, str) or table not in schema.TABLE_OWNERS
           for table in denied):
        raise ValueError("read denials name only declared tables")


class HookState:
    def __init__(self, *, ledger_path: str | None, token: approvals.AttemptToken | None = None):
        self._ledger_path = ledger_path
        self.token = token
        self._records_turn = None

    @property
    def ledger_path(self) -> str | None:
        return self._ledger_path


@dataclass(frozen=True)
class SubmitContext:
    sender: SeatRef
    git_state: GitState | None
    now_ms: Callable[[], int]
    directory: Directory
    submission_key: str
    after_admit: Callable[[sqlite3.Connection, "Admitted", header.Draft, "SubmitContext"], None] | None = None
    after_admit_writes: frozenset[str] = frozenset()
    store: EvidenceStore | None = None
    after_admit_reads_denied: frozenset[str] = frozenset({"bodies"})
    sender_check: Callable[[sqlite3.Connection], None] | None = None
    after_rollback: Callable[[sqlite3.Connection, "SubmitContext"], str | None] | None = None

    operator: OperatorPrincipal | None = None
    hook_state: HookState | None = None
    after_stamp: Callable[[sqlite3.Connection, "Stamp", "SubmitContext"], None] | None = None

    def __post_init__(self):
        _check_git_state(self.git_state)
        if self.operator is not None and type(self.operator) is not OperatorPrincipal:
            raise ValueError("operator must be an OperatorPrincipal or None")
        _validate_read_denials(self.after_admit_reads_denied)
        if (not isinstance(self.submission_key, str) or not self.submission_key
                or "\x00" in self.submission_key):
            raise ValueError("submission_key is a non-empty UTF-8 string without NUL")
        try:
            key_bytes = self.submission_key.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("submission_key must be UTF-8 encodable") from None
        if len(key_bytes) > 256:
            raise ValueError("submission_key is at most 256 UTF-8 bytes")
        if self.after_admit is not None and not callable(self.after_admit):
            raise ValueError("after_admit is callable or None")
        if self.after_stamp is not None and not callable(self.after_stamp):
            raise ValueError("after_stamp is callable or None")
        if self.after_rollback is not None:
            if not callable(self.after_rollback) or (self.after_admit is None and self.after_stamp is None):
                raise ValueError("after_rollback is callable and requires after_admit or after_stamp")
        if not isinstance(self.after_admit_writes, frozenset):
            raise ValueError("after_admit_writes is a frozenset of owned table names")
        for table in self.after_admit_writes:
            if (not isinstance(table, str) or table not in schema.TABLE_OWNERS
                    or schema.TABLE_OWNERS[table] not in HOOK_WRITE_OWNERS):
                raise ValueError("after_admit_writes names only declared hook-owned tables")
        if self.sender_check is not None and not callable(self.sender_check):
            raise ValueError("sender_check is callable or None")


@dataclass(frozen=True)
class Admitted:
    relay_id: str
    handle: int
    created_at_ms: int


def open_store(path):
    """A store connection with foreign keys on (O5) and the v3 schema."""
    conn = sqlite3.connect(path, timeout=5.0)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        schema.init_v3(conn)
    except BaseException:
        conn.close()
        raise
    return conn


_COUNTER_BITS = 74  # rand_a (12 bits) and rand_b (62 bits) as one counter


def new_uuid7(now_ms, last=None):
    """A UUIDv7 for now_ms, strictly greater than last when last is given:
    within or behind last's millisecond the counter steps on from last's."""
    if not isinstance(now_ms, int) or not 0 <= now_ms < 1 << 48:
        raise ValueError("now_ms out of range")
    counter = secrets.randbits(_COUNTER_BITS)
    if last is not None:
        value = int(last.replace("-", ""), 16)
        last_ms = value >> 80
        last_counter = ((value >> 64) & 0xFFF) << 62 | (value & ((1 << 62) - 1))
        if now_ms <= last_ms:
            now_ms, counter = last_ms, last_counter + 1
            if counter >> _COUNTER_BITS:
                now_ms, counter = last_ms + 1, 0
    value = ((now_ms << 80) | (0x7 << 76) | ((counter >> 62) << 64) | (0b10 << 62)
             | (counter & ((1 << 62) - 1)))
    text = "%032x" % value
    return "-".join((text[:8], text[8:12], text[12:16], text[16:20], text[20:]))


def _home():
    """The engine user's home from the password database, not $HOME (R8)."""
    return account_paths.account_home()


class _Lines:
    """Header line numbers by key, in order, for refusals the parser cannot place."""

    def __init__(self, data, header_bytes):
        self.by_key = {}
        text = data[:header_bytes].decode("utf-8")
        for number, line in enumerate(text.split("\n"), start=1):
            if line:
                self.by_key.setdefault(line.split(":", 1)[0], []).append(number)

    def of(self, key, index=0):
        numbers = self.by_key.get(key, ())
        return numbers[index] if index < len(numbers) else None


def _at(line, error):
    """Attach the header line to a refusal whose code carries none."""
    if "line" not in error.params and line is not None:
        error.refusal_line = line
    return error


class _CommitRaised(Exception):
    def __init__(self, error, admitted):
        self.error = error
        self.admitted = admitted
        super().__init__()


def submit(conn, ctx, data):
    """Admit one draft, or record one refusal and raise it."""
    if ctx.after_stamp is not None:
        raise ValueError("after_stamp is only valid for stamp operations")
    if conn in _READ_GUARDS:
        raise sqlite3.DatabaseError("admission is not allowed during a read guard")
    if getattr(conn, "autocommit", None) is False:
        raise ValueError("submit requires legacy transaction control or autocommit True")
    if conn in _HOOK_FRAMES:
        raise sqlite3.DatabaseError("nested admission is not allowed during a hook")
    if conn in _CHECK_FRAMES:
        raise sqlite3.DatabaseError("nested admission is not allowed during a sender check")
    if conn.execute("PRAGMA foreign_keys").fetchone() != (1,):
        raise ValueError("the store connection has foreign keys off; open it with open_store")
    if ctx.hook_state is None:
        with closing(conn.execute("PRAGMA database_list")) as cursor:
            path = next((name for _, db, name in cursor if db == "main"), None)
        ctx = replace(ctx, hook_state=HookState(ledger_path=path))
    own_holder = ctx.hook_state
    now = ctx.now_ms()
    try:
        if ctx.sender_check is not None:
            replay = _checked_replay(conn, ctx, data)
            if replay is not None:
                return replay
        return _admit(conn, ctx, data, now)
    except _CommitRaised as failed:
        code = getattr(failed.error, "sqlite_errorcode", None)
        busy = code is not None and code & 0xFF == 5
        refusal = errors.error_for("E-ADMISSION-COMMIT", hook=_hook_name(ctx.after_admit))
        try:
            conn.execute("BEGIN IMMEDIATE")
            stored = conn.execute("SELECT 1 FROM relays WHERE id = ?",
                                  (failed.admitted.relay_id,)).fetchone()
            if stored is not None:
                if ctx.hook_state is own_holder and own_holder.token is not None:
                    approvals.resolve_commit_raised(conn, own_holder.token)
                conn.execute("ROLLBACK")
                return failed.admitted
            answer = _run_after_rollback(conn, ctx)
            _refusal_row(conn, ctx, data, now, refusal)
            approvals.commit(conn)
        except Exception:
            _rollback_if_open(conn)
            raise _unknown_admission(ctx, variant=None if busy else "commit-unconfirmed") from None
        except BaseException:
            _rollback_if_open(conn)
            raise
        _reservation_detail(refusal, answer, ctx)
        raise refusal from None
    except sqlite3.ProgrammingError as error:
        if (ctx.after_rollback is not None
                and getattr(error, "_admission_hook_failed", False)
                and _transaction_state(conn) == "closed"):
            raise _unknown_admission(ctx) from None
        raise
    except errors.EngineError as error:
        if error.code == "E-STORE-BUSY":
            raise
        if (ctx.after_rollback is not None
                and getattr(error, "_admission_hook_failed", False)):
            try:
                conn.execute("BEGIN IMMEDIATE")
                answer = _run_after_rollback(conn, ctx)
                _refusal_row(conn, ctx, data, now, error)
                approvals.commit(conn)
            except Exception:
                _rollback_if_open(conn)
                raise _unknown_admission(ctx) from None
            except BaseException:
                _rollback_if_open(conn)
                raise
            _reservation_detail(error, answer, ctx)
        else:
            _record_refusal(conn, ctx, data, now, error)
        raise


class GuardedConnection(Protocol):
    """A connection surface that scopes Engine guards without owning the transaction."""

    def execute(self, sql, parameters=()): ...
    def executemany(self, sql, seq): ...

    @property
    def in_transaction(self) -> bool: ...

    def guard(self, authorizer, progress=None) -> ContextManager[None]: ...


class _LocalGuarded:
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self._layer = (None, None)

    def execute(self, sql, parameters=()):
        return self._conn.execute(sql, parameters)

    def executemany(self, sql, seq):
        return self._conn.executemany(sql, seq)

    @property
    def in_transaction(self) -> bool:
        return self._conn.in_transaction

    @contextmanager
    def guard(self, authorizer, progress=None):
        previous = self._layer
        self._layer = (authorizer, progress)
        change_progress = progress is not previous[1]
        try:
            # Installing the authorizer invalidates cached statement permissions.
            self._conn.set_authorizer(authorizer)
            if change_progress:
                self._conn.set_progress_handler(progress, 1 if progress is not None else 0)
            yield
        finally:
            self._layer = previous
            if change_progress:
                try:
                    self._conn.set_progress_handler(previous[1], 1 if previous[1] is not None else 0)
                except sqlite3.Error:
                    pass
            try:
                self._conn.set_authorizer(previous[0])
            except sqlite3.Error:
                pass


def local_guarded(conn: sqlite3.Connection) -> GuardedConnection:
    """Scope Engine guards on a raw local connection."""
    return _LocalGuarded(conn)


def _guarded(conn: sqlite3.Connection | GuardedConnection) -> GuardedConnection:
    if isinstance(conn, sqlite3.Connection):
        return local_guarded(conn)
    return conn


# On the local path Engine owns the authorizer and progress-handler slots.
# A hook can change connection attributes, including isolation_level and autocommit,
# whose changes outlive the submit.
# This SQL write boundary trusts Python code in the process, including calls to
# set_authorizer, set_progress_handler and blobopen.
# Read denials cover cooperating code, not prepared statements already being stepped;
# schema objects created inside the hook can outlive its read boundary.
_HOOK_FRAMES = {}
_READ_GUARDS = {}
_CHECK_FRAMES = {}


def _hook_name(hook):
    module = getattr(hook, "__module__", type(hook).__module__)
    qualname = getattr(hook, "__qualname__", type(hook).__qualname__)
    if not isinstance(module, str) or not isinstance(qualname, str):
        return "relay_engine.submit.unknown_hook"
    name = module + "." + qualname
    return name if errors._is_hook_name(name) else "relay_engine.submit.unknown_hook"


def _transaction_state(conn):
    try:
        return "active" if conn.in_transaction else "ended"
    except sqlite3.ProgrammingError:
        return "closed"


@contextmanager
def _hook_frame(conn, ctx, name):
    reads = {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT,
             sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
    writes = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}
    def authorize(action, table, column, database, trigger):
        if action == sqlite3.SQLITE_READ and table in ctx.after_admit_reads_denied:
            return sqlite3.SQLITE_DENY
        if action in reads:
            return sqlite3.SQLITE_OK
        if action in writes and database == "main" and table in ctx.after_admit_writes:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    guarded = _guarded(conn)

    def progress():
        # Prepared VMs are not re-authorized; stop them after any conflict rollback.
        return 0 if guarded.in_transaction else 1

    try:
        _HOOK_FRAMES[conn] = (ctx, guarded, progress)
        with guarded.guard(authorize, progress=progress):
            yield
    finally:
        _HOOK_FRAMES.pop(conn, None)


def _run_hook(conn, ctx, admitted, draft):
    if ctx.after_admit is None:
        return
    name = _hook_name(ctx.after_admit)
    try:
        with _hook_frame(conn, ctx, name):
            failure = None
            try:
                ctx.after_admit(conn, admitted, draft, ctx)
            except errors.EngineError as exc:
                if _transaction_state(conn) == "closed":
                    failure = sqlite3.ProgrammingError(
                        "the admission hook closed the store connection")
                else:
                    failure = exc
            except Exception as exc:
                state = _transaction_state(conn)
                if state == "closed":
                    failure = sqlite3.ProgrammingError(
                        "the admission hook closed the store connection")
                elif state == "ended":
                    failure = errors.error_for("E-ADMISSION-HOOK", variant="ended-transaction",
                                               hook=name)
                else:
                    if isinstance(exc, approvals.RecordsFault):
                        refusal = approvals.records_refusal(exc, ctx.sender.project_id)
                        if refusal is not None:
                            raise refusal from exc
                    kind = type(exc).__name__
                    if not errors._is_hook_kind(kind):
                        kind = "Exception"
                    failure = errors.error_for("E-ADMISSION-HOOK", hook=name, kind=kind)
            if failure is not None:
                raise failure
            state = _transaction_state(conn)
            if state == "closed":
                raise sqlite3.ProgrammingError(
                    "the admission hook closed the store connection")
            if state == "ended":
                raise errors.error_for("E-ADMISSION-HOOK", variant="ended-transaction",
                                       hook=name) from None
    except (errors.EngineError, sqlite3.ProgrammingError) as error:
        if ctx.after_rollback is not None:
            # Only an error from this call is eligible for recovery, never a
            # parser, snapshot or sender-check refusal before the hook ran.
            error._admission_hook_failed = True
        raise


def _run_after_rollback(conn, ctx):
    with _hook_frame(conn, ctx, _hook_name(ctx.after_rollback)):
        answer = ctx.after_rollback(conn, ctx)
        if _transaction_state(conn) != "active":
            raise RuntimeError("the recovery hook ended its transaction")
        if answer not in (None, "voided", "already-voided"):
            raise ValueError("the recovery hook returned an invalid result")
        return answer


def _rollback_if_open(conn):
    try:
        if _transaction_state(conn) == "active":
            conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def _unknown_admission(ctx, *, variant=None):
    return errors.error_for("E-ADMISSION-UNKNOWN", variant=variant,
                            hook=_hook_name(ctx.after_admit))


def _reservation_detail(error, answer, ctx):
    if answer == "already-voided":
        error.params.setdefault("hook", _hook_name(ctx.after_admit))
        error.reservation = "undone-with-notice"


def _run_sender_check(conn, ctx):
    """D7: the sender check under a read-only frame, inside the caller's transaction.

    The authorizer allows only reads, with the hook's read denials, so the
    check cannot write, begin or end a transaction, attach, detach or set a
    pragma; while it runs, submit on this connection refuses as a nested
    admission, and no hook frame exists for system filing. An EngineError it
    raises is a refusal; anything else, or a check that ends the transaction
    or closes the connection, is a fault."""
    reads = {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT,
             sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
    denied = ctx.after_admit_reads_denied

    def authorize(action, table, column, database, trigger):
        if action == sqlite3.SQLITE_READ and table in denied:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK if action in reads else sqlite3.SQLITE_DENY
    try:
        _CHECK_FRAMES[conn] = ctx
        with _guarded(conn).guard(authorize):
            ctx.sender_check(conn)
            state = _transaction_state(conn)
            if state == "closed":
                raise sqlite3.ProgrammingError("the sender check closed the store connection")
            if state == "ended":
                raise sqlite3.ProgrammingError("the sender check ended the transaction")
    finally:
        _CHECK_FRAMES.pop(conn, None)


def run_sender_check(conn, ctx, *, restore_authorizer) -> None:
    """Run the caller's check under Engine's read-only frame in a raw transaction."""
    def refused(reason):
        return errors.error_for("E-SYSTEM-REVIEW-REFUSED", reason=reason)

    if (not isinstance(conn, sqlite3.Connection) or conn in _READ_GUARDS
            or conn in _HOOK_FRAMES or conn in _CHECK_FRAMES):
        raise refused("the sender check requires a raw connection outside guards and hooks")
    if _transaction_state(conn) != "active":
        raise refused("the sender check requires an open transaction")
    if ctx.sender_check is None:
        raise refused("the caller context must carry a sender check")
    if restore_authorizer is not None and not callable(restore_authorizer):
        raise refused("the caller must supply its authorizer callback or None")

    try:
        _run_sender_check(conn, ctx)
    finally:
        # A closed connection has no authorizer to restore. Keep the check's fault.
        if _transaction_state(conn) != "closed":
            conn.set_authorizer(restore_authorizer)


def replay_in_snapshot(conn, ctx, data) -> Admitted | None:
    """Check the current sender and replay key in the caller's open transaction."""
    if not conn.in_transaction:
        raise RuntimeError("snapshot replay requires an open transaction")
    _run_sender_check(conn, ctx)
    return _replay(conn, ctx, data, before_lock=True)


def _checked_replay(conn, ctx, data):
    """D6 step 1: end the local read transaction before any preparation."""
    conn.execute("BEGIN")
    try:
        return replay_in_snapshot(conn, ctx, data)
    finally:
        if _transaction_state(conn) == "active":
            conn.execute("ROLLBACK")


def file_system_relay(conn, ctx, data):
    """Engine filing inside this connection's active hook; owns no transaction."""
    frame = _HOOK_FRAMES.get(conn)
    if frame is None or frame[0] is not ctx or not conn.in_transaction:
        raise RuntimeError("system filing requires this connection's active admission hook")
    system = SeatRef(SYSTEM, SYSTEM, SYSTEM, ctx.sender.team_instance_id,
                     ctx.sender.project_id)
    internal = replace(ctx, sender=system, after_admit=None, after_rollback=None,
                       after_admit_writes=frozenset(), sender_check=None, operator=None, hook_state=None)
    _, guarded, progress = frame
    with guarded.guard(None, progress=progress):
        conn.execute("SAVEPOINT engine_system_filing")
        try:
            admitted = _admit(conn, internal, data, ctx.now_ms(), _system=True)
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK TO engine_system_filing")
                conn.execute("RELEASE engine_system_filing")
            raise
        conn.execute("RELEASE engine_system_filing")
        return admitted


def file_system_review_request(conn, ctx, *, bundle, to, subject, body_lines,
                               restore_authorizer) -> Admitted:
    """File one review in the caller's writer transaction without committing it."""
    return _file_system_request(
        conn, ctx, kind="REVIEW", needs="review", bundle=bundle, to=to,
        subject=subject, body_lines=body_lines, restore_authorizer=restore_authorizer,
    )


def file_system_notice(conn, ctx, *, bundle, to, subject, body_lines,
                       restore_authorizer) -> Admitted:
    """File one notice in the caller's writer transaction without committing it."""
    return _file_system_request(
        conn, ctx, kind="SITREP", needs="none", bundle=bundle, to=to,
        subject=subject, body_lines=body_lines, restore_authorizer=restore_authorizer,
    )


def _file_system_request(conn, ctx, *, kind, needs, bundle, to, subject, body_lines,
                         restore_authorizer) -> Admitted:
    def refused(reason):
        return errors.error_for("E-SYSTEM-REVIEW-REFUSED", reason=reason)

    if (not isinstance(conn, sqlite3.Connection) or conn in _READ_GUARDS
            or conn in _HOOK_FRAMES or conn in _CHECK_FRAMES):
        raise refused("a raw writer connection outside guards and hooks is required")
    try:
        active = conn.in_transaction
    except sqlite3.ProgrammingError:
        active = False
    if not active:
        raise refused("an open writer transaction is required")
    if any(value is not None for value in (
            ctx.after_admit, ctx.after_stamp, ctx.after_rollback, ctx.sender_check, ctx.operator)):
        raise refused("the caller context must not carry hooks, a sender check or an operator")
    sender = ctx.sender
    if sender.seat_id in schema.SPECIALS or not sender.seat_id or not sender.team_instance_id:
        raise refused("the caller must be a real seat")
    if restore_authorizer is not None and not callable(restore_authorizer):
        raise refused("the caller must supply its authorizer callback or None")

    def one_line(value):
        return isinstance(value, str) and "\r" not in value and "\n" not in value

    def address_error(reason):
        return errors.error_for("E-ADDRESS", line=2, field="TO",
                                value=header._display(to if isinstance(to, str) else ""), reason=reason)

    if not one_line(to) or not to or "," in to:
        raise address_error("exactly one address is required")
    if not one_line(bundle) or not bundle:
        raise refused("the request must name an existing bundle in the caller's project")
    if not one_line(subject):
        raise refused("the subject must be one line")
    if not isinstance(body_lines, Sequence) or isinstance(body_lines, (str, bytes, bytearray)):
        raise refused("the body must be a sequence of lines")
    body_lines = tuple(body_lines)
    if not all(one_line(line) for line in body_lines):
        raise refused("each body line must be text without a line break")
    try:
        data = ("\n".join((f"KIND: {kind}", f"TO: {to}", f"BUNDLE: {bundle}",
                           f"NEEDS: {needs}", f"SUBJECT: {subject}", "")) + "\n"
                + "".join(line + "\n" for line in body_lines)).encode("utf-8")
    except UnicodeEncodeError:
        raise refused("the request must be UTF-8 text") from None
    draft = header.parse(data)

    with closing(conn.execute(
        "SELECT 1 FROM seats s JOIN team_instances t ON t.id = s.team_instance_id"
        " WHERE s.id = ? AND t.id = ? AND t.project_id = ?",
        (sender.seat_id, sender.team_instance_id, sender.project_id),
    )) as cursor:
        if cursor.fetchone() is None:
            raise refused("the caller must be a real seat in the named team and project")
    with closing(conn.execute(
        "SELECT 1 FROM bundles WHERE project_id = ? AND name = ?",
        (sender.project_id, draft.bundle),
    )) as cursor:
        if cursor.fetchone() is None:
            raise refused("the request must name an existing bundle in the caller's project")

    system = SeatRef(SYSTEM, SYSTEM, SYSTEM, sender.team_instance_id, sender.project_id)
    try:
        recipient = ctx.directory.resolve(draft.to[0], system)
    except header.AddressRefused as error:
        raise address_error(error.reason) from None
    if (recipient.project_id != sender.project_id or
            not recipient.seat_id or recipient.seat_id in schema.SPECIALS):
        raise address_error("the address must name a seat in the caller's project")

    class ReviewDirectory:
        def resolve(self, address, sender):
            # Admission can only see the single, already resolved address.
            if address != draft.to[0] or sender != system:
                raise header.AddressRefused("not this review's checked address")
            return recipient

    internal = replace(ctx, sender=system, directory=ReviewDirectory(), git_state=None,
                       after_admit_writes=frozenset(), hook_state=None)
    now = ctx.now_ms()
    try:
        conn.set_authorizer(None)
        conn.execute("SAVEPOINT engine_system_review").close()
        try:
            admitted = _admit(conn, internal, data, now, _system=True)
            conn.execute("RELEASE engine_system_review").close()
        except BaseException as error:
            try:
                conn.execute("ROLLBACK TO engine_system_review").close()
                conn.execute("RELEASE engine_system_review").close()
            except sqlite3.Error as cleanup:
                error.add_note(f"system review savepoint cleanup failed: {cleanup}")
            if isinstance(error, sqlite3.Error):
                code = getattr(error, "sqlite_errorcode", 0) & 0xff
                if code == sqlite3.SQLITE_BUSY:
                    raise errors.error_for("E-STORE-BUSY") from error
                if code == sqlite3.SQLITE_READONLY:
                    raise refused("the connection is read-only") from error
            raise
        return admitted
    finally:
        conn.set_authorizer(restore_authorizer)


_NOTICE_BY_EVENT = {
    (None, "held", None): "xproject-notice-held",
    ("allowed", "held", None): "xproject-notice-held-again",
}
_NOTICE_BY_STATE = {
    ("allowed", "receiver_stopped"): "xproject-notice-waiting-stopped",
    ("delivered", None): "xproject-notice-delivered",
    ("denied", None): "xproject-notice-denied",
    ("returned", "destination_not_active"): "xproject-notice-returned-gone",
    ("returned", "recipient_not_found"): "xproject-notice-returned-seat",
}
NOTICE_KINDS = frozenset((*_NOTICE_BY_EVENT.values(), *_NOTICE_BY_STATE.values()))


def file_xproject_notice(conn_p, project_id: str, event_id: int, kind: str, subject: str,
                         body_lines: Sequence[str], now_ms: int, *,
                         restore_authorizer: Callable | None) -> str | None:
    """File and receipt a known transfer event in the caller's P writer job."""
    if (not isinstance(conn_p, sqlite3.Connection) or conn_p in _READ_GUARDS
            or conn_p in _HOOK_FRAMES or conn_p in _CHECK_FRAMES):
        raise RuntimeError("transfer notice requires the raw P writer connection")
    try:
        if not conn_p.in_transaction:
            raise RuntimeError("transfer notice requires an open transaction")
        if kind not in NOTICE_KINDS:
            raise ValueError("unknown transfer notice kind")
        with closing(conn_p.execute(
            "SELECT e.from_state, e.to_state, e.reason, r.id, r.bundle_id,"
            " s.id, s.role, t.id, t.name"
            " FROM xproject_events e JOIN relays r ON r.id = e.relay_id"
            " JOIN seats s ON s.id = r.sender_seat_id"
            " JOIN team_instances t ON t.id = s.team_instance_id AND t.project_id = r.project_id"
            " WHERE e.event_id = ? AND r.project_id = ?", (event_id, project_id),
        )) as cursor:
            row = cursor.fetchone()
        if row is None:
            raise ValueError("unknown transfer notice event")
        before, state, reason, parent_id, bundle, seat, role, team_id, team = row
        if kind != _NOTICE_BY_EVENT.get((before, state, reason), _NOTICE_BY_STATE.get((state, reason))):
            raise ValueError("notice kind does not match transfer event")
        with closing(conn_p.execute(
            "SELECT 1 FROM xproject_notices WHERE event_id = ?", (event_id,),
        )) as cursor:
            if cursor.fetchone() is not None:
                return None

        if not isinstance(subject, str) or "\r" in subject or "\n" in subject:
            raise ValueError("notice subject is one line")
        if isinstance(body_lines, (str, bytes)) or any(
                not isinstance(line, str) or "\r" in line or "\n" in line for line in body_lines):
            raise ValueError("notice body contains lines without terminators")
        address = addresses.render(addresses.Address(team=team, role=role))
        sender = SeatRef(SYSTEM, SYSTEM, SYSTEM, team_id, project_id)
        directory = TableDirectory(conn_p, project_id)
        try:
            recipient = directory.resolve(address, sender)
            if recipient.seat_id != seat:
                raise header.AddressRefused("the original sender seat no longer has that address")
        except header.AddressRefused as refused:
            raise errors.error_for(
                "E-ADDRESS", line=2, field="TO", value=header._display(address), reason=refused.reason,
            ) from None
        ctx = SubmitContext(sender, None, lambda: now_ms, directory, f"xproject-notice-{event_id}")
        data = ("\n".join(("KIND: SITREP", f"TO: {address}", f"PARENT: {parent_id}",
                           "NEEDS: none", f"SUBJECT: {subject}", "")) + "\n"
                + "".join(line + "\n" for line in body_lines)).encode("utf-8")

        conn_p.set_authorizer(None)
        conn_p.execute("SAVEPOINT engine_xproject_notice").close()
        try:
            admitted = _admit(conn_p, ctx, data, now_ms, _system=True,
                              _notice_parent=(parent_id, bundle))
            conn_p.execute(
                "INSERT INTO xproject_notices(event_id, notice_relay_id, filed_at) VALUES (?, ?, ?)",
                (event_id, admitted.relay_id, now_ms),
            ).close()
            conn_p.execute("RELEASE engine_xproject_notice").close()
            return admitted.relay_id
        except BaseException as error:
            try:
                conn_p.execute("ROLLBACK TO engine_xproject_notice").close()
                conn_p.execute("RELEASE engine_xproject_notice").close()
            except sqlite3.Error as rollback_error:
                error.add_note(f"transfer notice savepoint cleanup failed: {rollback_error}")
            raise
    finally:
        conn_p.set_authorizer(restore_authorizer)


# The internal name is outside header._BUNDLE's grammar. The ordinary spelling
# below passes header validation but is never looked up by the system route.
_LIVENESS_BUNDLE = "@liveness"
_LIVENESS_HEADER_BUNDLE = "liveness"


@dataclass(frozen=True)
class LivenessCondition:
    """One flag in P, with a qualified relay origin and one addressee reference."""
    rule: str
    relay_id: str
    origin_project_id: str
    seat_id: str | None = None
    foreign_address: str | None = None

    @property
    def key(self) -> str:
        if (self.seat_id is None) == (self.foreign_address is None):
            raise ValueError("liveness condition needs exactly one addressee reference")
        addressee = self.seat_id if self.seat_id is not None else self.foreign_address
        if self.rule == "unopened":
            return f"unopened:{self.relay_id}:{addressee}"
        if self.rule == "idle":
            return f"idle:{addressee}"
        raise ValueError("unknown liveness rule")


def file_liveness_notice(conn_p, project_id, condition: LivenessCondition,
                         recipients: tuple[str, ...], subject: str, body: str, now_ms: int,
                         *, restore_authorizer: Callable | None) -> str:
    """File one P9 relay and open its condition atomically in P's writer turn."""
    from relay_engine import queries

    if (not isinstance(conn_p, sqlite3.Connection) or conn_p in _READ_GUARDS
            or conn_p in _HOOK_FRAMES or conn_p in _CHECK_FRAMES):
        raise RuntimeError("liveness notice requires the raw P writer connection")
    try:
        if not conn_p.in_transaction:
            raise RuntimeError("liveness notice requires an open transaction")
        if not recipients:
            raise ValueError("liveness notice needs at least one recipient")
        key = condition.key
        with closing(conn_p.execute(
            "SELECT 1 FROM liveness_notices WHERE project_id = ? AND condition_key = ?"
            " AND cleared_at IS NULL", (project_id, key),
        )) as cursor:
            if cursor.fetchone() is not None:
                raise ValueError("liveness notice condition is already open")
        if not all(isinstance(line, str) and "\n" not in line and "\r" not in line
                   for line in (subject, body)):
            raise ValueError("liveness notice subject and body each need one line")

        serving = frozenset(queries.serving_orchestrators(conn_p, project_id))
        if any(seat_id not in serving for seat_id in recipients):
            raise ValueError("liveness notice recipient is not serving this project")
        destination = []
        for seat_id in recipients:
            with closing(conn_p.execute(
                "SELECT t.name, s.role FROM seats s JOIN team_instances t ON t.id = s.team_instance_id"
                " WHERE s.id = ?", (seat_id,),
            )) as cursor:
                team_name, role = cursor.fetchone()
            destination.append(addresses.render(addresses.Address(team=team_name, role=role)))
        parent = None
        team_id = None
        foreign = condition.origin_project_id != project_id
        if foreign:
            route = f"BUNDLE: {_LIVENESS_HEADER_BUNDLE}"
        else:
            with closing(conn_p.execute(
                "SELECT id, bundle_id, team_instance_id FROM relays WHERE id = ? AND project_id = ?",
                (condition.relay_id, project_id),
            )) as cursor:
                row = cursor.fetchone()
            if row is None:
                raise ValueError("unknown local relay for liveness notice")
            parent = row[:2]
            team_id = row[2]
            route = f"PARENT: {parent[0]}"

        sender = SeatRef(SYSTEM, SYSTEM, SYSTEM, team_id, project_id)
        ctx = SubmitContext(sender, None, lambda: now_ms, TableDirectory(conn_p, project_id),
                            "liveness-notice")
        data = (f"KIND: SITREP\nTO: {', '.join(destination)}\n{route}\n"
                f"NEEDS: none\nSUBJECT: {subject}\n\n{body}\n").encode("utf-8")
        conn_p.set_authorizer(None)
        conn_p.execute("SAVEPOINT engine_liveness_notice").close()
        try:
            admitted = _admit(conn_p, ctx, data, now_ms, _system=True,
                              _notice_parent=parent, _liveness_root=foreign)
            conn_p.execute(
                "INSERT INTO liveness_notices (project_id, rule, condition_key, seat_id,"
                " foreign_address, notice_relay_id, filed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (project_id, condition.rule, key, condition.seat_id, condition.foreign_address,
                 admitted.relay_id, now_ms),
            ).close()
            conn_p.execute("RELEASE engine_liveness_notice").close()
            return admitted.relay_id
        except BaseException as error:
            try:
                conn_p.execute("ROLLBACK TO engine_liveness_notice").close()
                conn_p.execute("RELEASE engine_liveness_notice").close()
            except sqlite3.Error as rollback_error:
                error.add_note(f"liveness notice savepoint cleanup failed: {rollback_error}")
            raise
    finally:
        conn_p.set_authorizer(restore_authorizer)


def clear_liveness_notice(conn_p, project_id, condition_key, now_ms):
    """Close only P's open occurrence without filing a relay."""
    conn_p.execute(
        "UPDATE liveness_notices SET cleared_at = ? WHERE project_id = ?"
        " AND condition_key = ? AND cleared_at IS NULL", (now_ms, project_id, condition_key),
    ).close()


def _refusal_row(conn, ctx, data, now, error):
    line = error.params.get("line", getattr(error, "refusal_line", None))
    conn.execute(
        "INSERT INTO refusals (project_id, seat_id, special, code, line, at, draft_sha256)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ctx.sender.project_id, *party_columns(ctx.sender.seat_id), error.code,
         line if isinstance(line, int) else None, now,
         hashlib.sha256(data).hexdigest()))


def _record_refusal(conn, ctx, data, now, error):
    with _busy_answer():
        conn.execute("BEGIN IMMEDIATE")
    try:
        _refusal_row(conn, ctx, data, now, error)
        with _busy_answer():
            conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


@contextmanager
def _busy_answer():
    """Only the enclosed engine statement owns this busy answer."""
    try:
        yield
    except sqlite3.OperationalError as error:
        code = getattr(error, "sqlite_errorcode", None)
        if code is not None and code & 0xFF == 5:
            raise errors.error_for("E-STORE-BUSY") from None
        raise


def _replay(conn, ctx, data, *, before_lock: bool):
    """The persisted receipt belongs to one party and the exact input bytes."""
    with _busy_answer() if before_lock else nullcontext():
        row = conn.execute(
            "SELECT id, handle, created_at, draft_sha256 FROM relays"
            " WHERE coalesce(sender_seat_id, sender_special) = ? AND submission_key = ?",
            (ctx.sender.seat_id, ctx.submission_key)).fetchone()
    if row is None:
        return None
    if row[3] != hashlib.sha256(data).hexdigest():
        raise errors.error_for("E-SUBMISSION-KEY-REUSED")
    return Admitted(row[0], row[1], row[2])


@dataclass(frozen=True)
class TurnRefusal:
    error: errors.EngineError
    answer: str | None


class RouteChanged(Exception):
    """A classified project no longer has the same active route."""


@dataclass(frozen=True)
class ForeignTarget:
    project_id: str
    relay_id: str
    handle: int
    opened_at: int | None


@dataclass(frozen=True)
class ProjectChecks:
    project_id: str
    seats: tuple[tuple[str, str, str, SeatRef | header.AddressRefused], ...]
    replies: Mapping[str, ForeignTarget | None]
    stopped: bool = False


def check_project(conn_x: GuardedConnection, project_id: str, reader_project_id: str,
                  seat_id: str, addresses: Sequence[tuple[str, str, str]],
                  spellings: Sequence[str], *, release) -> ProjectChecks:
    """Prove seats, then the addressed and released relay targets in this ledger."""
    directory = TableDirectory(conn_x, project_id)
    # Every address here is qualified; only the receiver's project is looked up.
    sender = SeatRef(seat_id, "", "", None, reader_project_id)
    seats = []
    for address, field, role in addresses:
        try:
            proof = directory.resolve(address, sender)
        except header.AddressRefused as refused:
            proof = refused
        seats.append((address, field, role, proof))
    replies = {}
    for spelling in spellings:
        if spelling not in replies:
            replies[spelling] = _foreign_target(conn_x, project_id, reader_project_id,
                                                seat_id, spelling, release)
    return ProjectChecks(project_id, tuple(seats), replies)


def _foreign_target(conn, project_id, reader_project_id, seat_id, spelling, release):
    from relay_engine import queries

    value = spelling.partition("@")[0]
    if value.startswith("#"):
        predicate, value = "handle = ?", int(value[1:])
    else:
        predicate = "id = ?"
    with closing(conn.execute(
        "SELECT id, handle, body_sha256 FROM relays WHERE project_id = ? AND " + predicate,
        (project_id, value),
    )) as cursor:
        row = cursor.fetchone()
    if row is None:
        return None
    relay_id, handle, digest = row
    reader = queries.ForeignReader(reader_project_id, seat_id)
    recipient = queries._foreign_recipient(conn, relay_id, reader, digest)
    if recipient is None:
        return None
    role, _, opened_at = recipient
    target = queries.ForeignReadTarget(relay_id, digest, project_id, reader_project_id,
                                       seat_id, role)
    try:
        queries._check_foreign_release(conn, target, release, in_turn=True)
    except ValueError:
        return None
    return ForeignTarget(project_id, relay_id, handle, opened_at)


def admit_in_turn(sender: GuardedConnection, ctx, data,
                  checks: Mapping[str, ProjectChecks],
                  attempt: "AdmissionAttempt | None" = None) -> Admitted | TurnRefusal | None:
    """Admit or record one refusal. The transfer writer alone commits the turn."""
    from relay_engine import store_layout

    if ctx.after_stamp is not None:
        raise ValueError("after_stamp is only valid for stamp operations")
    now = ctx.now_ms()
    ctx = replace(ctx, directory=TransferDirectory(sender, ctx.sender.project_id, checks))
    sender.execute("SAVEPOINT engine_transfer_admission").close()
    try:
        for project in store_layout.declared_order(False, checks):
            for address, field, _, proof in checks[project].seats:
                if isinstance(proof, header.AddressRefused):
                    draft = header.parse(data)
                    lines = _Lines(data, draft.header_bytes)
                    raise errors.error_for("E-ADDRESS", line=lines.of(field), field=field,
                                           value=header._display(address), reason=proof.reason)
        admitted = _admit(sender, ctx, data, now, _turn=True, _attempt=attempt)
    except errors.EngineError as error:
        sender.execute("ROLLBACK TO engine_transfer_admission").close()
        sender.execute("RELEASE engine_transfer_admission").close()
        if attempt is not None and getattr(error, "_admission_hook_failed", False):
            attempt.refusal = error
            return None
        _refusal_row(sender, ctx, data, now, error)
        return TurnRefusal(error, None)
    sender.execute("RELEASE engine_transfer_admission").close()
    return admitted


def _admit(conn, ctx, data, now, *, _system=False, _turn=False, _attempt=None,
           _notice_parent: tuple[str, str | None] | None = None, _liveness_root=False):
    if (_notice_parent is not None or _liveness_root) and (not _system or _turn):
        raise RuntimeError("notice routing requires system filing in the P writer job")
    # With a sender check, submit has already run the checked replay lookup (D6 step 1).
    checked = not _system and ctx.sender_check is not None
    replay = None if _system or checked else _replay(conn, ctx, data, before_lock=not _system)
    if replay is not None:
        return replay
    try:
        draft = header.parse(data)
    except errors.EngineError as error:
        if _notice_parent is not None and error.params.get("field") in {"PARENT", "BUNDLE"}:
            raise RuntimeError("notice header must name its event's PARENT and omit BUNDLE") from error
        raise
    if _notice_parent is not None and (draft.parent != _notice_parent[0] or draft.bundle is not None):
        raise RuntimeError("notice header must name its event's PARENT and omit BUNDLE")
    if _liveness_root:
        if (_notice_parent is not None or draft.parent is not None
                or draft.bundle != _LIVENESS_HEADER_BUNDLE or (draft.kind, draft.needs) != ("SITREP", "none")):
            raise RuntimeError("liveness root requires an unparented system notice")
        draft = replace(draft, bundle=_LIVENESS_BUNDLE)
    lines = _Lines(data, draft.header_bytes)
    opens_import_bundle = draft.parent is not None and draft.bundle is not None
    if _system and opens_import_bundle:
        raise errors.error_for("E-FIELD-FORBIDDEN", variant="bundle",
                               line=lines.of("BUNDLE"), field="BUNDLE",
                               rule=header.IMPORTED_PARENT_BUNDLE_RULE)
    sender = ctx.sender
    # Before the write lock: a slow checkout or a large file digest holds no
    # lock (PR-3 fold S2); relays and recipients rows are append-only.
    resolved = (_recipients(ctx, draft, lines, with_seats=True) if _turn
                else _recipients(ctx, draft, lines))
    recipients = [(seat.seat_id, role) for seat, role in resolved] if _turn else resolved
    local_recipients = ([(seat.seat_id, role) for seat, role in resolved
                         if seat.project_id == sender.project_id] if _turn else recipients)
    reply_checks = {"foreign": ctx.directory.replies} if _turn else {}
    parent = (_notice_parent if _notice_parent is not None
              else _parent(conn, sender, draft, lines, before_lock=not _system, **reply_checks))
    foreign_parent = parent if isinstance(parent, ForeignTarget) else None
    local_parent = parent if foreign_parent is None else None
    if not _system and local_parent is not None and local_parent[1] is not None:
        with _busy_answer() if not _turn else nullcontext():
            with closing(conn.execute(
                "SELECT 1 FROM bundles WHERE id = ? AND project_id = ? AND name = ?",
                (local_parent[1], sender.project_id, _LIVENESS_BUNDLE),
            )) as cursor:
                reserved = cursor.fetchone() is not None
        if reserved:
            raise errors.error_for("E-BUNDLE-LIVENESS-RESERVED", line=lines.of("PARENT"))
    opens_import_bundle = opens_import_bundle and foreign_parent is None
    answers = _answers(conn, sender, draft, lines, parent, before_lock=not _system, **reply_checks)
    targets = _references(conn, ctx, draft, lines, before_lock=not _system)
    if _turn:
        _check_finding_refs(draft, lines, targets)
    transitions = _transitions(draft, lines)
    snapshot_plan = _snapshot_plan(draft, lines, targets)
    if not _system and not _turn:
        with _busy_answer():
            conn.execute("BEGIN IMMEDIATE")
    committed = False
    try:
        if checked:
            _run_sender_check(conn, ctx)  # D6 step 3: again, under the write lock
        # Reference resolution preceded the lock; another writer may have
        # committed this party/key while we were resolving that input.
        replay = None if _system else _replay(conn, ctx, data, before_lock=False)
        if replay is not None:
            if not _turn:
                conn.execute("ROLLBACK")
            return replay
        if _authenticated_implementation_report(conn, checked, sender, draft):
            if foreign_parent is not None:
                raise errors.error_for("E-PARENT-NOT-GRANT",
                                       line=lines.of("PARENT"), value=header._display(draft.parent))
            _require_report_grant(conn, sender, draft, lines, local_parent)
        if opens_import_bundle:
            local_parent = _parent(conn, sender, draft, lines, before_lock=False, **reply_checks)
            _require_unbundled_import(conn, local_parent, draft, lines)
        repository_id = None if _system else _repository(conn, sender, draft, lines)
        _check_findings(conn, sender, transitions)
        locks = _lock_plan(conn, sender, draft, lines, local_parent, targets)
        handle, created, relay_id = _identity(conn, sender.project_id, now)
        if opens_import_bundle:
            bundle_id = _bundle(conn, sender, draft.bundle, created, fresh_line=lines.of("BUNDLE"))
        elif local_parent is not None:
            bundle_id = local_parent[1]
        elif draft.bundle is not None:
            bundle_id = _bundle(conn, sender, draft.bundle, created)
        else:
            bundle_id = None
        local_parent_id = None if local_parent is None else local_parent[0]
        parent_digest_id = foreign_parent.relay_id if foreign_parent is not None else local_parent_id
        answer_digest_ids = tuple(a.relay_id if isinstance(a, ForeignTarget) else a
                                  for a in answers)
        git_state_id = _write_git_state(conn, ctx.git_state, created)
        conn.execute(
            "INSERT INTO relays (id, handle, project_id, team_instance_id, bundle_id, kind,"
            " verdict, needs, subject, parent_id, sender_seat_id, sender_special, sender_role,"
            " created_at, body_sha256, meta_sha256, body_bytes, header_bytes, git_state_id, repository_id,"
            " submission_key, draft_sha256)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (relay_id, handle, sender.project_id, sender.team_instance_id, bundle_id,
             draft.kind, draft.verdict, draft.needs, draft.subject,
             local_parent_id, *party_columns(sender.seat_id),
             sender.role, created, hashlib.sha256(draft.body).hexdigest(),
             meta_digest(draft, parent_digest_id, targets, answer_digest_ids,
                         repository_id=repository_id),
             len(draft.body),
             draft.header_bytes, git_state_id, repository_id, None if _system else ctx.submission_key,
             None if _system else hashlib.sha256(data).hexdigest()))
        conn.execute("INSERT INTO bodies (relay_id, body) VALUES (?, ?)",
                     (relay_id, draft.body))
        conn.executemany(
            "INSERT INTO recipients (relay_id, seat_id, special, role) VALUES (?, ?, ?, ?)",
            [(relay_id, *party_columns(seat_id), role) for seat_id, role in local_recipients])
        if local_parent_id is not None:
            conn.execute(
                "INSERT INTO edges (id, from_relay_id, ordinal, kind, target_type, spelling,"
                " target_relay_id) VALUES (?, ?, 1, 'parent', 'relay', ?, ?)",
                (new_uuid7(created), relay_id, draft.parent, local_parent_id))
        if foreign_parent is not None:
            _write_foreign_edge(conn, relay_id, "parent", 1, foreign_parent, draft.parent)
        edge_ids = _write_references(conn, relay_id, created, targets)
        _write_snapshots(conn, ctx.store, relay_id, created, edge_ids, snapshot_plan)
        conn.executemany("UPDATE snapshots SET locked_by = ?, locked_at = ?"
                         " WHERE handle = ? AND locked_by IS NULL",
                         [(relay_id, created, h) for h in locks])
        _write_findings(conn, sender, draft, relay_id, bundle_id, edge_ids, created)
        _write_transitions(conn, sender, transitions, relay_id, created)
        if local_parent_id is not None and _notice_parent is None:
            _write_answered_by(conn, local_parent_id, sender.seat_id, relay_id)
        for ordinal, answer in enumerate(answers, 1):
            if isinstance(answer, ForeignTarget):
                _write_foreign_edge(conn, relay_id, "answers", ordinal, answer,
                                    draft.answers[ordinal - 1])
            else:
                _write_answered_by(conn, answer, sender.seat_id, relay_id)
        # an admission is the sender's activity (PR-3 fold R6), committed with it;
        # a special (operator, system) is not a seat and records none, as in note_activity
        if sender.seat_id not in schema.SPECIALS:
            conn.execute("INSERT INTO seat_activity (seat_id, last_request_at) VALUES (?, ?)"
                         " ON CONFLICT (seat_id) DO UPDATE SET last_request_at ="
                         " max(last_request_at, excluded.last_request_at)",
                         (sender.seat_id, created))
        if _turn:
            _admit_transfers(conn, ctx.directory.checks, sender, resolved, relay_id, draft, created)
        if not _system:
            admitted = Admitted(relay_id, handle, created)
            if _attempt is not None:
                _attempt.hook_reached = True
            _run_hook(conn, ctx, admitted, draft)
            if _attempt is not None:
                _attempt.receipt = admitted
        if not _system and not _turn:
            try:
                token = ctx.hook_state.token if ctx.hook_state is not None else None
                if token is None:
                    approvals.commit(conn)
                else:
                    approvals.commit(conn, transaction=token)
                committed = True
            except approvals.CommitRefused as error:
                kind = type(error.__cause__).__name__
                if not errors._is_hook_kind(kind):
                    kind = "Exception"
                refusal = errors.error_for("E-ADMISSION-HOOK", hook=_hook_name(ctx.after_admit),
                                           kind=kind)
                if ctx.after_rollback is not None:
                    refusal._admission_hook_failed = True
                raise refusal from None
            except Exception as error:
                if ctx.after_rollback is not None:
                    # The enclosing handler retains the original rollback before
                    # submit receives this private commit-only signal.
                    raise _CommitRaised(error, admitted) from None
                code = getattr(error, "sqlite_errorcode", None)
                if (isinstance(error, sqlite3.OperationalError)
                        and code is not None and code & 0xFF == 5):
                    raise errors.error_for("E-STORE-BUSY") from None
                raise
    except BaseException:
        if not _system and not _turn:
            try:
                active = conn.in_transaction
            except sqlite3.ProgrammingError:
                active = False
            if active:
                conn.execute("ROLLBACK")
        raise
    finally:
        if not _system and not _turn and ctx.hook_state is not None:
            approvals.end_turn(ctx.hook_state, "committed" if committed else "discarded")
    return Admitted(relay_id, handle, created)


def _admit_transfers(conn, checks, sender, resolved, relay_id, draft, created):
    # xproject depends on submit for its permission-management entry points.
    from relay_engine import held_relays, store_layout, xproject

    grouped = {}
    for seat, role in resolved:
        if seat.project_id != sender.project_id:
            grouped.setdefault(seat.project_id, []).append(
                held_relays.Recipient(seat.seat_id, seat.address, role))
    digest = hashlib.sha256(draft.body).hexdigest()
    for project in store_layout.declared_order(False, grouped):
        decision = xproject.decide(conn, relay_id, project, digest)
        facts = held_relays.ReceiverFacts(route="active", stopped=checks[project].stopped,
                                         seats="present")
        held_relays.admit(conn, relay_id, project, digest, grouped[project], decision, facts, created)


_DIGEST_TARGET = {"relay": ("target_relay_id",), "path": ("target_path",),
                  "git": ("target_repository_id", "target_commit", "target_path",
                          "target_line_start", "target_line_end")}


def meta_digest(draft, parent_id=None, targets=(), answers=(), repository_id=None):
    """sha256 of the parsed fields in JCS form (DD § 5, erratum E1): list
    whitespace is gone after parsing, and addresses are never case-folded.
    PARENT and each REF enter as their resolved targets, so equivalent
    spellings converge (PR-3 fold S10): #<n>, #<n>@<project> and the UUID of
    one relay; ~/ and the path it expands to; a branch and its commit."""
    fields = {
        "kind": draft.kind, "to": list(draft.to), "cc": list(draft.cc),
        "parent": parent_id, "bundle": draft.bundle, "verdict": draft.verdict,
        "needs": draft.needs, "subject": draft.subject,
        "refs": [{"type": target["target_type"],
                  **{column: target.get(column) for column in _DIGEST_TARGET[target["target_type"]]}}
                 for _, target in targets],
        "findings": [{"severity": f.severity, "check": f.check_index, "summary": f.summary}
                     for f in draft.findings],
        "fixes": [list(fix) for fix in draft.fixes],
        "resolves": [list(resolve) for resolve in draft.resolves],
    }
    if answers:
        fields["answers"] = list(answers)
    if repository_id is not None:
        fields["repository"] = repository_id
    return hashlib.sha256(jcs.jcs_encode(fields)).hexdigest()


def _repository(conn, sender, draft, lines):
    """Resolve the signed name inside admission's write transaction."""
    if draft.repo is None:
        return None
    row = conn.execute(
        "SELECT id FROM repositories WHERE project_id = ? AND name = ?",
        (sender.project_id, draft.repo)).fetchone()
    if row is None:
        raise errors.error_for("E-REPO-UNKNOWN", line=lines.of("REPO"),
                               value=header._display(draft.repo))
    return row[0]


def _recipients(ctx, draft, lines, *, with_seats=False):
    result, seats = [], set()
    for field, role, named in (("TO", "to", draft.to), ("CC", "cc", draft.cc)):
        for address in named:
            try:
                seat = ctx.directory.resolve(address, ctx.sender)
            except header.AddressRefused as refused:
                raise errors.error_for(
                    "E-ADDRESS", line=lines.of(field), field=field,
                    value=header._display(address), reason=refused.reason) from None
            key = (seat.project_id, seat.seat_id) if with_seats else seat.seat_id
            if key in seats:
                raise errors.error_for(
                    "E-ADDRESS", line=lines.of(field), field=field,
                    value=header._display(address),
                    reason="names the same seat as an earlier address")
            seats.add(key)
            result.append((seat if with_seats else seat.seat_id, role))
    return result


def _find_relay(conn, project_id, spelling, *, before_lock: bool):
    """(id, bundle_id) of a relay of the project by #<n> or UUID, or None."""
    with _busy_answer() if before_lock else nullcontext():
        if spelling.startswith("#"):
            row = conn.execute("SELECT id, bundle_id FROM relays WHERE project_id = ? AND handle = ?",
                               (project_id, int(spelling[1:]))).fetchone()
        else:
            row = conn.execute("SELECT id, bundle_id FROM relays WHERE project_id = ? AND id = ?",
                               (project_id, spelling)).fetchone()
    return row


def _local_reply_target(conn, sender, spelling, code, params, *, before_lock: bool, foreign=()):
    if spelling in foreign:
        if (target := foreign[spelling]) is not None:
            return target
        raise errors.error_for(code, variant="foreign", **params)
    target, qualified, project = spelling.partition("@")
    if qualified:
        with _busy_answer() if before_lock else nullcontext():
            own = conn.execute("SELECT 1 FROM projects WHERE id = ? AND name = ?",
                               (sender.project_id, project)).fetchone()
        if own is None:
            raise errors.error_for(code, variant="foreign", **params)
    return _find_relay(conn, sender.project_id, target, before_lock=before_lock)


def _answers(conn, sender, draft, lines, parent, *, before_lock: bool,
             foreign=()) -> tuple[str | ForeignTarget, ...]:
    """Resolve addressed, opened and distinct answers before taking the write lock."""
    resolved = []

    def key(value):
        if isinstance(value, ForeignTarget):
            return (value.project_id, value.relay_id)
        return (sender.project_id, value)

    seen = (set() if parent is None else
            {key(parent if isinstance(parent, ForeignTarget) else parent[0])})
    for index, spelling in enumerate(draft.answers):
        params = {"line": lines.of("ANSWERS", index), "value": header._display(spelling)}
        row = _local_reply_target(conn, sender, spelling, "E-ANSWERS-UNKNOWN", params,
                                  before_lock=before_lock, foreign=foreign)
        if row is None:
            raise errors.error_for("E-ANSWERS-UNKNOWN", **params)
        if isinstance(row, ForeignTarget):
            answer = row
            if answer.opened_at is None:
                raise errors.error_for("E-ANSWERS-UNOPENED", **params)
        else:
            answer = row[0]
            with _busy_answer() if before_lock else nullcontext():
                recipient = conn.execute(
                    "SELECT opened_at FROM recipients WHERE relay_id = ? AND " + party_sql() + " = ?",
                    (answer, sender.seat_id)).fetchone()
            if recipient is None:
                raise errors.error_for("E-ANSWERS-NOT-ADDRESSED", **params)
            if recipient[0] is None and sender.seat_id != OPERATOR_SEAT_ID:
                raise errors.error_for("E-ANSWERS-UNOPENED", **params)
        canonical = key(answer)
        if canonical in seen:
            raise errors.error_for("E-ANSWERS-REPEATED", **params)
        seen.add(canonical)
        resolved.append(answer)
    return tuple(resolved)


def _parent(conn, sender, draft, lines, *, before_lock: bool, foreign=()):
    if draft.parent is None:
        return None
    line = lines.of("PARENT")
    params = {"line": line, "value": header._display(draft.parent)}
    row = _local_reply_target(conn, sender, draft.parent, "E-PARENT-UNKNOWN", params,
                              before_lock=before_lock, foreign=foreign)
    if row is None:
        raise errors.error_for("E-PARENT-UNKNOWN", **params)
    if isinstance(row, ForeignTarget):
        return row
    with _busy_answer() if before_lock else nullcontext():
        member = conn.execute(
            "SELECT 1 FROM relays WHERE id = ? AND " + party_sql("sender_") + " = ?"
            " UNION ALL SELECT 1 FROM recipients WHERE relay_id = ? AND " + party_sql() + " = ?",
            (row[0], sender.seat_id, row[0], sender.seat_id)).fetchone()
    if member is None:
        raise errors.error_for("E-PARENT-NOT-MEMBER", line=line,
                               value=header._display(draft.parent))
    return row


def _authenticated_implementation_report(conn, checked, sender, draft):
    # The served writer supplied and just rechecked the current seat binding.
    # Read the persisted role under that same lock rather than trusting draft data.
    if not checked or (draft.kind, draft.needs) != ("IMPL", "review"):
        return False
    with closing(conn.execute("SELECT role FROM seats WHERE id = ?", (sender.seat_id,))) as cursor:
        return cursor.fetchone() == ("implementer",)


def _require_report_grant(conn, sender, draft, lines, parent):
    if parent is None:
        raise errors.error_for("E-FIELD-REQUIRED", field="PARENT",
                               rule="an implementation report names its implementation dispatch")
    # Existing rows are earlier: admission has not yet allocated the new
    # project's handle or timestamp. Include both persisted TO arc stores.
    with closing(conn.execute(
        "SELECT r.kind, r.needs,"
        " r.submission_key IS NOT NULL AND r.draft_sha256 IS NOT NULL,"
        " NOT EXISTS (SELECT 1 FROM imported_relays i WHERE i.relay_id = r.id),"
        " EXISTS (SELECT 1 FROM repositories p WHERE p.id = r.repository_id AND p.project_id = r.project_id),"
        " (SELECT count(*) FROM recipients c WHERE c.relay_id = r.id AND c.role = 'to'),"
        " EXISTS (SELECT 1 FROM recipients c WHERE c.relay_id = r.id AND c.role = 'to' AND c.seat_id = ?),"
        " NOT EXISTS (SELECT 1 FROM xproject_recipients x WHERE x.relay_id = r.id AND x.role = 'to')"
        " FROM relays r WHERE r.id = ? AND r.project_id = ?",
        (sender.seat_id, parent[0], sender.project_id),
    )) as cursor:
        grant = cursor.fetchone()
    params = {"line": lines.of("PARENT"), "value": header._display(draft.parent)}
    if grant is None:
        raise errors.error_for("E-PARENT-UNKNOWN", **params)
    kind, needs, submitted, not_imported, repo, local_count, addressed, no_foreign_to = grant
    if (kind, needs) != ("IMPL", "act"):
        raise errors.error_for("E-PARENT-WRONG-KIND", **params)
    if not (submitted and not_imported and repo and local_count == 1 and addressed and no_foreign_to):
        raise errors.error_for("E-PARENT-NOT-GRANT", **params)


def _require_unbundled_import(conn, parent, draft, lines):
    params = {"line": lines.of("PARENT"), "value": header._display(draft.parent)}
    if parent[1] is not None:
        raise errors.error_for("E-BUNDLE-PARENT-HAS-BUNDLE", **params)
    imported = conn.execute("SELECT 1 FROM imported_relays WHERE relay_id = ? LIMIT 1",
                            (parent[0],)).fetchone()
    if imported is None:
        raise errors.error_for("E-BUNDLE-PARENT-NOT-IMPORTED", **params)


def _bundle(conn, sender, name, created, *, fresh_line=None):
    """Open the project's named bundle or join it when permitted (A2)."""
    row = conn.execute("SELECT id FROM bundles WHERE project_id = ? AND name = ?",
                       (sender.project_id, name)).fetchone()
    if row is not None:
        if fresh_line is not None:
            raise errors.error_for("E-BUNDLE-NAME-TAKEN", line=fresh_line, value=name)
        return row[0]
    bundle_id = new_uuid7(created)
    conn.execute("INSERT INTO bundles (id, project_id, team_instance_id, name, opened_by_seat_id,"
                 " opened_by_special) VALUES (?, ?, ?, ?, ?, ?)",
                 (bundle_id, sender.project_id, sender.team_instance_id, name,
                  *party_columns(sender.seat_id)))
    return bundle_id


def _references(conn, ctx, draft, lines, *, before_lock: bool):
    """Each REF resolved and digested, before anything is written."""
    targets = []
    for index, text in enumerate(draft.refs):
        line = lines.of("REF", index)
        try:
            targets.append((text, _resolve(
                conn, ctx, refs.parse_ref(text),
                keep=SNAPSHOT_BYTES_MAX if draft.kind in SNAPSHOT_KINDS and draft.needs == "review" else 0,
                before_lock=before_lock)))
        except errors.EngineError as error:
            raise _at(line, error)
    return targets


def _check_finding_refs(draft, lines, targets):
    # Findings store local edge IDs. A foreign check must not be lost as NULL.
    for index, finding in enumerate(draft.findings):
        cited = finding.check_index
        if cited is not None:
            text, target = targets[cited - 1]
            if "_foreign" in target:
                raise errors.error_for("E-FINDING-NO-CHECK", variant="foreign",
                                       line=lines.of("FINDING", index), cited=str(cited),
                                       value=header._display(text))


def _resolve(conn, ctx, spec, *, keep=0, before_lock: bool):
    if spec.kind == "relay":
        handle, _, project = spec.relay.partition("@")
        project_id = ctx.sender.project_id
        if project:
            if isinstance(ctx.directory, TransferDirectory) and spec.relay in ctx.directory.replies:
                target = ctx.directory.replies[spec.relay]
                if target is not None:
                    return {"target_type": "relay", "target_relay_id": target.relay_id,
                            "_foreign": target}
                raise errors.error_for("E-REF-UNRESOLVED", variant="foreign",
                                       value=header._display(spec.text))
            with _busy_answer() if before_lock else nullcontext():
                named = conn.execute("SELECT id FROM projects WHERE name = ?", (project,)).fetchone()
            if ctx.sender_check is not None or isinstance(ctx.directory, TransferDirectory):
                if named is None or named[0] != project_id:
                    raise errors.error_for("E-REF-UNRESOLVED", variant="foreign",
                                           value=header._display(spec.text))
            elif named is None:
                # Preserve the legacy shared-ledger lookup outside served admission.
                raise errors.error_for("E-REF-UNRESOLVED", variant="relay", value=header._display(spec.text),
                                       reason="no project %s" % header._display(project, 40))
            else:
                project_id = named[0]
        row = _find_relay(conn, project_id, handle, before_lock=before_lock)
        if row is None:
            raise errors.error_for("E-REF-UNRESOLVED", variant="relay", value=header._display(spec.text),
                                   reason="no relay %s in project %s" % (
                                       header._display(handle, 40),
                                       header._display(project or ctx.sender.project_id, 40)))
        return {"target_type": "relay", "target_relay_id": row[0]}
    if spec.kind == "path":
        path = spec.path
        if path.startswith("~/"):
            try:
                home = _home()
            except KeyError:  # a uid with no password entry is a real host (PR-3 fold Q1)
                raise errors.error_for(
                    "E-REF-UNRESOLVED", value=header._display(spec.text),
                    reason="this user has no home directory in the password database") from None
            path = os.path.join(home, path[2:])
        digest, length, kept = refs.read_file(Path(path), keep)
        return {"target_type": "path", "target_path": path,
                "digest_at_submit": digest, "_length": length, "_bytes": kept}
    with _busy_answer() if before_lock else nullcontext():
        known = conn.execute("SELECT id FROM repositories WHERE project_id = ? AND name = ?",
                             (ctx.sender.project_id, spec.repo)).fetchone()
    checkout = None if known is None else ctx.directory.checkout(spec.repo)
    if checkout is None:
        raise errors.error_for("E-REF-UNRESOLVED", value=header._display(spec.text),
                               reason=("repository %s is not known to this project"
                                       if known is None else
                                       "repository %s has no registered checkout in this project")
                               % header._display(spec.repo, 40))
    resolved = refs.resolve_git(checkout, spec)
    return {"target_type": "git", "target_repository_name": spec.repo,
            "target_repository_id": known[0], "target_rev": spec.rev,
            "target_commit": resolved.commit, "target_path": spec.path,
            "target_line_start": spec.line_start, "target_line_end": spec.line_end,
            "digest_at_submit": resolved.blob_sha, "_checkout": checkout}


_EDGE_COLUMNS = ("target_type", "target_relay_id", "target_repository_name",
                 "target_repository_id", "target_rev",
                 "target_commit", "target_path", "target_line_start", "target_line_end",
                 "digest_at_submit")


def _write_foreign_edge(conn, relay_id, kind, ordinal, target, spelling):
    conn.execute(
        "INSERT INTO foreign_edges (relay_id, kind, ordinal, source_project_id,"
        " target_relay_id, target_handle, spelling) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (relay_id, kind, ordinal, target.project_id, target.relay_id, target.handle, spelling),
    ).close()


def _write_references(conn, relay_id, created, targets):
    edge_ids = []
    for ordinal, (spelling, target) in enumerate(targets, start=1):
        if (foreign := target.get("_foreign")) is not None:
            _write_foreign_edge(conn, relay_id, "ref", ordinal, foreign, spelling)
            edge_ids.append(None)
            continue
        edge_id = new_uuid7(created)
        conn.execute(
            "INSERT INTO edges (id, from_relay_id, ordinal, kind, spelling, %s)"
            " VALUES (?, ?, ?, 'ref', ?, %s)" % (", ".join(_EDGE_COLUMNS),
                                                 ", ".join("?" * len(_EDGE_COLUMNS))),
            (edge_id, relay_id, ordinal, spelling,
             *[target.get(column) for column in _EDGE_COLUMNS]))
        edge_ids.append(edge_id)
    return edge_ids


def _artifact(target):
    """The artifact a file or Git target names, as snapshots key it."""
    if target["target_type"] == "path":
        return target["target_path"]
    if target["target_type"] == "git":
        return "%s:%s" % (target["target_repository_id"], target["target_path"])
    return None


def _snapshot_plan(draft, lines, targets):
    """(ref index, artifact, sha256, length, bytes or None) for each file or
    Git target of a review request (DD § 17)."""
    if draft.kind not in SNAPSHOT_KINDS or draft.needs != "review":
        return []
    plan = []
    for index, (_, target) in enumerate(targets):
        artifact = _artifact(target)
        if artifact is None:
            continue
        if target["target_type"] == "path":
            plan.append((index, artifact, target["digest_at_submit"], target["_length"],
                         target["_bytes"]))
            continue
        try:
            blob = refs.read_blob(target["_checkout"], target["digest_at_submit"])
        except errors.EngineError as error:
            raise _at(lines.of("REF", index), error)
        plan.append((index, artifact, hashlib.sha256(blob).hexdigest(), len(blob), None))
    return plan


def _lock_plan(conn, sender, draft, lines, parent, targets):
    """Handles of the request's snapshots an approve locks; an approve from a
    non-TO seat, naming none of them, or naming a changed one is refused."""
    if draft.verdict != "approve" or parent is None:
        return []
    snapshots = conn.execute(
        "SELECT s.handle, s.artifact, e.digest_at_submit FROM snapshots s"
        " JOIN edges e ON e.id = s.edge_id WHERE s.relay_id = ? ORDER BY s.handle",
        (parent[0],)).fetchall()
    if not snapshots:
        return []
    request = conn.execute("SELECT handle FROM relays WHERE id = ?", (parent[0],)).fetchone()[0]
    line = lines.of("VERDICT")
    if conn.execute("SELECT 1 FROM recipients WHERE relay_id = ? AND coalesce(seat_id, special) = ? AND role = 'to'",
                    (parent[0], sender.seat_id)).fetchone() is None:
        raise errors.error_for("E-SNAPSHOT-NOT-TO", line=line, handle=request)
    named = {}
    for index, (_, target) in enumerate(targets):
        artifact = _artifact(target)
        if artifact is not None:
            named.setdefault(artifact, []).append((index, target["digest_at_submit"]))
    referenced = [row for row in snapshots if row[1] in named]
    if not referenced:
        raise errors.error_for("E-SNAPSHOT-NO-REF", line=line, handle=request)
    for artifact, citations in named.items():
        digests = {digest for _, name, digest in referenced if name == artifact}
        if not digests:
            continue
        for index, now in citations:
            if now not in digests:
                raise errors.error_for("E-SNAPSHOT-STALE", line=lines.of("REF", index),
                                       value=header._display(artifact), handle=request)
    return [handle for handle, artifact, digest in referenced
            if any(now == digest for _, now in named[artifact])]


def _write_snapshots(conn, store, relay_id, created, edge_ids, plan):
    """Snapshot rows, and their bytes in the evidence store once per digest."""
    last = conn.execute("SELECT coalesce(max(handle), 0) FROM snapshots").fetchone()[0]
    for handle, (index, artifact, sha, length, data) in enumerate(plan, start=last + 1):
        if store is None:
            data = None
        if data is not None and store.captured_by(sha) is None:
            key = store.put(data)
            if key != sha:
                raise ValueError("the evidence store keyed the bytes as %r, not their sha256"
                                 % (key,))
        conn.execute(
            "INSERT INTO snapshots (id, handle, relay_id, edge_id, artifact, content_sha256,"
            " bytes_len, has_bytes) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (new_uuid7(created), handle, relay_id, edge_ids[index], artifact, sha, length,
             int(data is not None)))


def _identity(conn, project_id, now):
    """Handle max+1, time strictly after the project's last, id after its last.
    One aggregate per statement, so each reads one end of its index (S7)."""
    last_handle = conn.execute("SELECT max(handle) FROM relays WHERE project_id = ?",
                               (project_id,)).fetchone()[0]
    last_created = conn.execute("SELECT max(created_at) FROM relays WHERE project_id = ?",
                                (project_id,)).fetchone()[0]
    created = now if last_created is None else max(now, last_created + 1)
    last_id = conn.execute("SELECT max(id) FROM relays WHERE project_id = ?",
                           (project_id,)).fetchone()[0]
    return (last_handle or 0) + 1, created, new_uuid7(created, last_id)


def _write_git_state(conn, state, created):
    if state is None or state.repository_id is None:
        return None
    state_id = new_uuid7(created)
    conn.execute(
        "INSERT INTO git_states (id, repository_id, head_commit, branch, dirty_paths,"
        " porcelain_sha256, measured_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (state_id, state.repository_id, state.head_commit, state.branch, state.dirty_paths,
         state.porcelain_sha256, created))
    return state_id


def _finding(conn, project_id, handle_text):
    return conn.execute(
        "SELECT id, status, raiser_seat_id, fixed_commit FROM findings"
        " WHERE project_id = ? AND handle = ?", (project_id, int(handle_text[1:]))).fetchone()


# DD § 8: each transition's allowed from-statuses, and its to-status
_FROM = {"fixes": ("open",), "fix-accepted": ("fixed",), "fix-refused": ("fixed",),
         "withdrawn": ("open", "fixed")}
_TO = {"fixes": "fixed", "fix-accepted": "fix-accepted", "fix-refused": "open",
       "withdrawn": "withdrawn"}


@dataclass(frozen=True)
class _Transition:
    line: int
    field: str  # FIXES or RESOLVE
    handle_text: str
    transition: str  # fixes, fix-accepted, fix-refused or withdrawn
    commit: str | None
    reason: str | None


def _transitions(draft, lines):
    """FIXES and RESOLVE lines as one list in header line order (PR-3 fold S8)."""
    result = [_Transition(lines.of("FIXES", index), "FIXES", handle_text, "fixes", commit, None)
              for index, (handle_text, commit) in enumerate(draft.fixes)]
    result += [_Transition(lines.of("RESOLVE", index), "RESOLVE", handle_text, transition, None,
                           reason)
               for index, (handle_text, transition, reason) in enumerate(draft.resolves)]
    return sorted(result, key=lambda item: item.line)


def _check_findings(conn, sender, transitions):
    """FIXES and RESOLVE rules against current statuses, in header line order,
    as if each earlier line of the same draft had applied."""
    status = {}
    for item in transitions:
        row = _known(conn, sender, item.handle_text, item.field, item.line)
        if (item.field == "RESOLVE" and row[2] != sender.seat_id
                and not (sender.role == ORCHESTRATOR_ROLE)):
            raise errors.error_for("E-RESOLVE-NOT-RAISER", line=item.line, value=item.handle_text)
        current = status.get(row[0], row[1])
        if current not in _FROM[item.transition]:
            raise errors.error_for("E-RESOLVE-STATE", line=item.line, field=item.field,
                                   transition=item.transition, value=item.handle_text,
                                   status=current)
        status[row[0]] = _TO[item.transition]


def _known(conn, sender, handle_text, field, line):
    row = _finding(conn, sender.project_id, handle_text)
    if row is None:
        raise errors.error_for("E-FINDING-UNKNOWN", line=line, field=field, value=handle_text)
    return row


def _write_findings(conn, sender, draft, relay_id, bundle_id, edge_ids, created):
    if not draft.findings:
        return
    next_handle = (conn.execute("SELECT max(handle) FROM findings WHERE project_id = ?",
                                (sender.project_id,)).fetchone()[0] or 0) + 1
    for offset, finding in enumerate(draft.findings):
        finding_id = new_uuid7(created)
        check_edge = (None if finding.check_index is None
                      else edge_ids[finding.check_index - 1])
        conn.execute(
            "INSERT INTO findings (id, handle, project_id, bundle_id, raised_in, raiser_seat_id,"
            " severity, check_edge_id, summary, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')",
            (finding_id, next_handle + offset, sender.project_id, bundle_id, relay_id,
             sender.seat_id, finding.severity, check_edge, finding.summary))
        _event(conn, finding_id, relay_id, "raised", "open", "open", None, None, created)


def _write_transitions(conn, sender, transitions, relay_id, created):
    """Each line's update and event, in header line order; each reads the
    status the line before it wrote."""
    for item in transitions:
        row = _finding(conn, sender.project_id, item.handle_text)
        to_status = _TO[item.transition]
        if item.field == "FIXES":
            conn.execute("UPDATE findings SET status = 'fixed', fixed_commit = ? WHERE id = ?",
                         (item.commit, row[0]))
        else:
            closed = to_status in ("fix-accepted", "withdrawn")
            conn.execute("UPDATE findings SET status = ?, resolved_in = ?, reason = ?"
                         " WHERE id = ?", (to_status, relay_id if closed else None, item.reason,
                                           row[0]))
        _event(conn, row[0], relay_id, item.transition, row[1], to_status, item.commit,
               item.reason, created)


def _event(conn, finding_id, relay_id, transition, from_status, to_status, commit, reason,
           created):
    conn.execute(
        "INSERT INTO finding_events (finding_id, relay_id, transition, from_status, to_status,"
        " fixed_commit, reason, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (finding_id, relay_id, transition, from_status, to_status, commit, reason, created))


def _write_answered_by(conn, parent_id, seat_id, relay_id):
    """The first child a recipient files answers the parent for that seat."""
    conn.execute("UPDATE recipients SET answered_by = ? WHERE relay_id = ? AND " + party_sql()
                 + " = ? AND answered_by IS NULL", (relay_id, parent_id, seat_id))


class TableDirectory:
    """A Directory over platform's tables (J2, J3): <team>.<role> in the sender's
    project or <team>.<role>@<project> names the seat of that role in the open
    team instance of that name; operator names the special."""

    def __init__(self, conn, project_id):
        self.conn, self.project_id = conn, project_id

    def resolve(self, address, sender):
        try:  # the grammar and the parts are platform's validator's alone (J1, J2, J-T1)
            parsed = addresses.parse_address(address)
        except addresses.AddressRefused as refused:
            raise header.address_refused(refused) from None
        if parsed.special is not None:
            return SeatRef(OPERATOR_SEAT_ID, address, parsed.special, None, sender.project_id)
        team, role, project_name = parsed.team, parsed.role, parsed.project
        if project_name:
            row = self.conn.execute("SELECT id FROM projects WHERE name = ?",
                                    (project_name,)).fetchone()
            if row is None:
                raise header.AddressRefused("no project is named %s" % project_name)
            project_id = row[0]
        else:
            project_id = sender.project_id
        instance = self.conn.execute(
            "SELECT id FROM team_instances WHERE project_id = ? AND name = ? AND closed_at IS NULL",
            (project_id, team)).fetchone()
        if instance is None:
            raise header.AddressRefused("no open team %s in that project" % team)
        row = self.conn.execute("SELECT id, state FROM seats WHERE team_instance_id = ? AND role = ?",
                                (instance[0], role)).fetchone()
        if row is None:
            raise header.AddressRefused("no seat %s in team %s" % (role, team))
        if row[1] == "stood-down":
            raise header.AddressRefused("the seat %s.%s is stood down" % (team, role))
        return SeatRef(row[0], address, role, instance[0], project_id)

    def checkout(self, repo):
        """The most recently seen open checkout of this project's repository named repo."""
        row = self.conn.execute(
            "SELECT c.path FROM repositories r JOIN repository_checkouts c ON c.repository_id = r.id"
            " WHERE r.project_id = ? AND r.name = ? AND c.ended_at IS NULL"
            " ORDER BY c.last_seen_at DESC LIMIT 1",
            (self.project_id, repo)).fetchone()
        return None if row is None else Path(row[0])

    def has_repository(self, repo):
        return self.conn.execute(
            "SELECT 1 FROM repositories WHERE project_id = ? AND name = ?",
            (self.project_id, repo)).fetchone() is not None


class TransferDirectory(TableDirectory):
    def __init__(self, conn, project_id, checks):
        super().__init__(conn, project_id)
        self.checks = checks
        self.proofs = {address: proof for check in checks.values()
                       for address, _, _, proof in check.seats}
        self.replies = {spelling: match for check in checks.values()
                        for spelling, match in check.replies.items()}

    def resolve(self, address, sender):
        if address in self.proofs:
            return self.proofs[address]
        return super().resolve(address, sender)


@contextmanager
def read_guard(conn, denied=frozenset({"bodies"})):
    """Deny cooperating code's table reads, retaining an outer guard, hook or sender check.

    This is not a sandbox: statements prepared before the guard keep their
    authorization while stepped, blobopen and other in-process Python can
    read any table, and schema objects created inside a guard outlive it.
    """
    _validate_read_denials(denied)
    frame = _HOOK_FRAMES.get(conn)
    if frame is not None:
        if not denied <= frame[0].after_admit_reads_denied:
            raise RuntimeError("a read guard inside a hook cannot deny more than the hook's own read denials")
        yield
        return
    check = _CHECK_FRAMES.get(conn)
    if check is not None:
        if not denied <= check.after_admit_reads_denied:
            raise RuntimeError("a read guard inside a sender check cannot deny more than the check's own read denials")
        yield
        return
    previous = _READ_GUARDS.get(conn)
    if previous is not None and denied <= previous[0]:
        yield
        return
    active = denied if previous is None else previous[0] | denied
    def authorize(action, table, column, database, trigger):
        if action == sqlite3.SQLITE_READ and table in active:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    try:
        _READ_GUARDS[conn] = (active, authorize)
        conn.set_authorizer(authorize)
        yield
    finally:
        if previous is None:
            _READ_GUARDS.pop(conn, None)
        else:
            _READ_GUARDS[conn] = previous
        failure = None
        try:
            conn.set_authorizer(None if previous is None else previous[1])
        except sqlite3.ProgrammingError as error:
            if _transaction_state(conn) != "closed":
                failure = error
        if failure is not None:
            raise failure
