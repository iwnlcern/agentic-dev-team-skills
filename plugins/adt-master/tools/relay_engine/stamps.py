"""Approval stamps, their system notices and retry custody."""

from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
import sqlite3

from relay_engine import approvals, errors, header, refs, schema, submit


@dataclass(frozen=True)
class StampPlan:
    project_id: str
    request_relay_id: str
    current: tuple[tuple[int, str], ...]


@dataclass(frozen=True)
class Stamp:
    approval_id: str
    request_relay_id: str
    notice_relay_id: str
    locked_handles: tuple[int, ...]
    at_ms: int


def _guards(conn, ctx):
    if conn in submit._READ_GUARDS or conn in submit._HOOK_FRAMES or conn in submit._CHECK_FRAMES:
        raise sqlite3.DatabaseError("nested stamping is not allowed")
    if ctx.sender.seat_id in schema.SPECIALS:
        raise ValueError("the approver must be a seat")


def _request_id(conn, project, request, *, before_lock):
    if not isinstance(request, str) or not (
            header._HANDLE.fullmatch(request) or header._UUID.fullmatch(request)):
        return None
    row = submit._find_relay(conn, project, request, before_lock=before_lock)
    return None if row is None else row[0]


def _request_row(conn, project, relay_id):
    return conn.execute(
        "SELECT handle, kind, needs, bundle_id, coalesce(sender_seat_id, sender_special)"
        " FROM relays WHERE project_id = ? AND id = ?", (project, relay_id)).fetchone()


def _snapshots(conn, relay_id):
    return conn.execute(
        "SELECT s.handle, s.artifact, e.spelling, e.digest_at_submit, s.locked_by"
        " FROM snapshots s JOIN edges e ON e.id = s.edge_id"
        " WHERE s.relay_id = ? ORDER BY s.handle", (relay_id,)).fetchall()


def _review(row):
    return row is not None and row[1] in ("DESIGN", "PLAN") and row[2] == "review"


def stamp_prepare(conn, ctx: submit.SubmitContext, request: str) -> StampPlan:
    """Resolve and measure the request's artifacts before the write lock."""
    _guards(conn, ctx)
    if conn.in_transaction:
        raise ValueError("stamp preparation requires no open transaction")
    project = ctx.sender.project_id
    relay_id = _request_id(conn, project, request, before_lock=True)
    with submit._busy_answer():
        if relay_id is None or not _review(_request_row(conn, project, relay_id)):
            raise errors.error_for("E-STAMP-NOT-REQUEST")
        snapshots = _snapshots(conn, relay_id)
    current = tuple((handle, submit._resolve(
        conn, ctx, refs.parse_ref(spelling), keep=0, before_lock=True)["digest_at_submit"])
                    for handle, _, spelling, _, _ in snapshots)
    return StampPlan(project, relay_id, current)


def _stored_party(conn, project, party):
    if party == submit.OPERATOR_SEAT_ID:
        return submit.SeatRef(party, party, party, None, project)
    team, role, team_id, party_project, name = conn.execute(
        "SELECT t.name, s.role, t.id, p.id, p.name"
        " FROM seats s JOIN team_instances t ON t.id = s.team_instance_id"
        " JOIN projects p ON p.id = t.project_id WHERE s.id = ?", (party,)).fetchone()
    address = f"{team}.{role}" + ("" if party_project == project else f"@{name}")
    return submit.SeatRef(party, address, role, team_id, party_project)


@dataclass(frozen=True)
class _NoticeDirectory:
    parties: dict[str, submit.SeatRef]

    def resolve(self, address, sender):
        return self.parties[address]


def _notice(conn, ctx, plan, request, snapshots, note):
    project = plan.project_id
    parent = plan.request_relay_id
    sender = _stored_party(conn, project, request[4])
    cc = [_stored_party(conn, project, party) for party, in conn.execute(
        "SELECT coalesce(seat_id, special) FROM recipients WHERE relay_id = ?"
        " AND role = 'cc' AND coalesce(seat_id, special) <> ? ORDER BY rowid",
        (parent, sender.seat_id))]
    approver = _stored_party(conn, project, ctx.sender.seat_id)
    now = ctx.now_ms()
    _, at, _ = submit._identity(conn, project, now)
    approval = submit.new_uuid7(at)
    lines = ["KIND: SITREP", f"TO: {sender.address}"]
    if cc:
        lines.append("CC: " + ", ".join(party.address for party in cc))
    lines += [f"PARENT: {parent}", "NEEDS: none", f"SUBJECT: Approved by {approver.address}",
              "", f"Approval {approval}", f"Approver {approver.address}", f"Time {at}"]
    lines.extend(f"{artifact}  {digest}" for _, artifact, _, digest, _ in snapshots)
    lines.extend(("", note, ""))
    system = submit.SeatRef(submit.SYSTEM, submit.SYSTEM, submit.SYSTEM,
                            approver.team_instance_id, project)
    internal = replace(ctx, sender=system, git_state=None, after_admit=None, after_stamp=None,
                       after_rollback=None, after_admit_writes=frozenset(), sender_check=None,
                       operator=None, hook_state=None,
                       directory=_NoticeDirectory({p.address: p for p in (sender, *cc)}))
    notice = submit._admit(conn, internal, "\n".join(lines).encode("utf-8"), now,
                           _system=True, _notice_parent=(parent, request[3]))
    return approval, notice


def _hook_error(ctx, *, variant=None, kind=None):
    name = submit._hook_name(ctx.after_stamp)
    if variant is not None:
        return errors.error_for("E-STAMP-HOOK", variant=variant, hook=name)
    return errors.error_for("E-STAMP-HOOK", hook=name,
                            kind=kind if errors._is_hook_kind(kind) else "Exception")


def _run_hook(conn, ctx, stamp):
    name = submit._hook_name(ctx.after_stamp)
    with submit._hook_frame(conn, ctx, name):
        failure = None
        try:
            ctx.after_stamp(conn, stamp, ctx)
        except Exception as exc:
            failure = exc
        state = submit._transaction_state(conn)
        if state == "closed":
            raise sqlite3.ProgrammingError("the stamp hook closed the store connection")
        if isinstance(failure, errors.EngineError):
            raise failure
        if state == "ended":
            raise _hook_error(ctx, variant="ended-transaction")
        if failure is not None:
            raise _hook_error(ctx, kind=type(failure).__name__)


def _step(conn, ctx, plan, note, attempt):
    _guards(conn, ctx)
    if not conn.in_transaction:
        raise ValueError("stamp_step requires a transaction")
    if not isinstance(plan, StampPlan) or plan.project_id != ctx.sender.project_id:
        raise ValueError("stamp plan belongs to another project or is not a StampPlan")
    relay_id = plan.request_relay_id
    request = _request_row(conn, plan.project_id, relay_id)
    if request is None:
        raise ValueError("stamp plan identifies no request in this project")
    seat = ctx.sender.seat_id
    handle = request[0]
    conn.execute("SAVEPOINT engine_stamp")
    try:
        if not _review(request):
            raise errors.error_for("E-STAMP-NOT-REQUEST")
        if conn.execute("SELECT 1 FROM recipients WHERE relay_id = ? AND seat_id = ?"
                        " AND role = 'to'", (relay_id, seat)).fetchone() is None:
            raise errors.error_for("E-SNAPSHOT-NOT-TO", variant="stamp", handle=handle)
        snapshots = _snapshots(conn, relay_id)
        if not snapshots:
            raise errors.error_for("E-STAMP-NO-SNAPSHOT")
        if not isinstance(note, str) or not 1 <= len(note) <= 200 or header._display(note, 200) != note:
            raise errors.error_for("E-STAMP-NOTE")
        current = dict(plan.current)
        stale = next((artifact for h, artifact, _, digest, _ in snapshots
                      if current.get(h) != digest), None)
        if stale is not None or len(plan.current) != len(current) or len(current) != len(snapshots):
            raise errors.error_for("E-SNAPSHOT-STALE", variant="stamp", handle=handle,
                                   value=header._display(stale if stale is not None else snapshots[0][1]))
        if conn.execute("SELECT 1 FROM approvals WHERE request_relay_id = ? AND approver_seat_id = ?",
                        (relay_id, seat)).fetchone() is not None:
            raise errors.error_for("E-STAMP-REPEATED")
        approval, notice = _notice(conn, ctx, plan, request, snapshots, note)
        at, notice_id = notice.created_at_ms, notice.relay_id
        conn.execute("INSERT INTO approvals (id, project_id, request_relay_id, approver_seat_id,"
                     " note, at, notice_relay_id, request_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (approval, plan.project_id, relay_id, seat, note, at, notice_id,
                      ctx.submission_key))
        conn.execute("UPDATE snapshots SET locked_by = ?, locked_at = ?, approval_id = ?"
                     " WHERE relay_id = ? AND locked_by IS NULL", (notice_id, at, approval, relay_id))
        conn.execute("UPDATE recipients SET opened_at = coalesce(opened_at, ?),"
                     " answered_by = coalesce(answered_by, ?) WHERE relay_id = ?"
                     " AND seat_id = ? AND role = 'to'", (at, notice_id, relay_id, seat))
        stamp = Stamp(approval, relay_id, notice_id,
                      tuple(h for h, _, _, _, locked in snapshots if locked is None), at)
        if ctx.after_stamp is not None:
            try:
                _run_hook(conn, ctx, stamp)
            except (errors.EngineError, sqlite3.ProgrammingError):
                if attempt is not None:
                    attempt.hook_failed = True
                raise
        conn.execute("RELEASE engine_stamp")
        return stamp
    except BaseException:
        if submit._transaction_state(conn) == "active":
            conn.execute("ROLLBACK TO engine_stamp")
            conn.execute("RELEASE engine_stamp")
        raise


def stamp_step(conn, ctx: submit.SubmitContext, plan: StampPlan, note: str) -> Stamp:
    """Stamp inside the caller's transaction without committing it."""
    return _step(conn, ctx, plan, note, None)


def _replay(conn, ctx, request, note, *, before_lock):
    with submit._busy_answer() if before_lock else nullcontext():
        row = conn.execute(
            "SELECT id, request_relay_id, notice_relay_id, at, note FROM approvals"
            " WHERE project_id = ? AND approver_seat_id = ? AND request_key = ?",
            (ctx.sender.project_id, ctx.sender.seat_id, ctx.submission_key)).fetchone()
        if row is None:
            return None
        approval, original, notice, at, original_note = row
        named = _request_id(conn, ctx.sender.project_id, request, before_lock=False)
        if named != original or note != original_note:
            raise errors.error_for("E-STAMP-KEY-REUSED")
        locks = tuple(handle for handle, in conn.execute(
            "SELECT handle FROM snapshots WHERE approval_id = ? ORDER BY handle", (approval,)))
    return Stamp(approval, original, notice, locks, at)


def stamp_replay(conn, ctx: submit.SubmitContext, request: str, note: str) -> Stamp | None:
    """Look up a seat's previous successful stamp without measuring any artifacts."""
    _guards(conn, ctx)
    return _replay(conn, ctx, request, note, before_lock=True)


@dataclass
class _Attempt:
    hook_failed: bool = False


def _refusal_data(plan, note, key):
    # Each UTF-8 field follows its own four-byte, unsigned big-endian length.
    parts = (plan.request_relay_id.encode("utf-8"), note.encode("utf-8"), key.encode("utf-8"))
    return b"".join(len(part).to_bytes(4, "big") + part for part in parts)


def _recover(conn, ctx, plan, note, refusal, *, stamp=None, variant=None):
    """Release reservations and record a refusal, or confirm an ambiguous commit."""
    try:
        conn.execute("BEGIN IMMEDIATE")
        if stamp is not None and conn.execute("SELECT 1 FROM approvals WHERE id = ?",
                                              (stamp.approval_id,)).fetchone() is not None:
            if ctx.hook_state.token is not None:
                approvals.resolve_commit_raised(conn, ctx.hook_state.token)
            conn.execute("ROLLBACK")
            return stamp
        answer = submit._run_after_rollback(conn, ctx)
        submit._refusal_row(conn, ctx, _refusal_data(plan, note, ctx.submission_key),
                           ctx.now_ms(), refusal)
        approvals.commit(conn)
    except Exception:
        submit._rollback_if_open(conn)
        raise errors.error_for("E-STAMP-UNKNOWN", variant=variant) from None
    except BaseException:
        submit._rollback_if_open(conn)
        raise
    if answer == "already-voided":
        refusal.params.setdefault("hook", submit._hook_name(ctx.after_stamp))
        refusal._reservation_note_key = "error-stamp-reservation-undone"
        refusal.reservation = "undone-with-notice"
    raise refusal from None


def stamp(conn, ctx: submit.SubmitContext, plan: StampPlan, note: str) -> Stamp:
    """Commit an approval stamp, or return the identical stored stamp for a retry."""
    _guards(conn, ctx)
    if getattr(conn, "autocommit", None) is False or conn.in_transaction:
        raise ValueError("stamp requires no open transaction and legacy or autocommit control")
    if conn.execute("PRAGMA foreign_keys").fetchone() != (1,):
        raise ValueError("the store connection has foreign keys off; open it with open_store")
    if not isinstance(plan, StampPlan) or plan.project_id != ctx.sender.project_id:
        raise ValueError("stamp plan belongs to another project or is not a StampPlan")
    if ctx.hook_state is None:
        with closing(conn.execute("PRAGMA database_list")) as cursor:
            path = next((name for _, db, name in cursor if db == "main"), None)
        ctx = replace(ctx, hook_state=submit.HookState(ledger_path=path))
    committed = False
    attempt = _Attempt()
    try:
        if ctx.sender_check is not None:
            with submit._busy_answer():
                conn.execute("BEGIN")
            try:
                submit._run_sender_check(conn, ctx)
                replay = _replay(conn, ctx, plan.request_relay_id, note, before_lock=True)
            finally:
                submit._rollback_if_open(conn)
            if replay is not None:
                return replay

        with submit._busy_answer():
            conn.execute("BEGIN IMMEDIATE")
        try:
            if ctx.sender_check is not None:
                submit._run_sender_check(conn, ctx)
            replay = _replay(conn, ctx, plan.request_relay_id, note, before_lock=False)
            if replay is not None:
                conn.execute("ROLLBACK")
                return replay
            result = _step(conn, ctx, plan, note, attempt)
        except BaseException as error:
            submit._rollback_if_open(conn)
            if not attempt.hook_failed or ctx.after_rollback is None:
                raise
            if submit._transaction_state(conn) == "closed":
                raise errors.error_for("E-STAMP-UNKNOWN") from None
            return _recover(conn, ctx, plan, note, error)

        try:
            token = ctx.hook_state.token
            if token is None:
                approvals.commit(conn)
            else:
                approvals.commit(conn, transaction=token)
        except approvals.CommitRefused as exc:
            submit._rollback_if_open(conn)
            error = _hook_error(ctx, kind=type(exc.__cause__).__name__)
            if ctx.after_rollback is None or ctx.after_stamp is None:
                raise error from None
            return _recover(conn, ctx, plan, note, error)
        except Exception as exc:
            submit._rollback_if_open(conn)
            if ctx.after_rollback is None:
                raise
            code = getattr(exc, "sqlite_errorcode", None)
            result = _recover(conn, ctx, plan, note, errors.error_for("E-STAMP-COMMIT"),
                              stamp=result,
                              variant=None if code is not None and code & 0xFF == 5
                              else "commit-unconfirmed")
        except BaseException:
            submit._rollback_if_open(conn)
            raise
        committed = True
        return result
    finally:
        approvals.end_turn(ctx.hook_state, "committed" if committed else "discarded")
