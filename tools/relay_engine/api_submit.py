"""Service-owned relay admission identity and context construction."""
import base64
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
import re
import sqlite3
from typing import Literal

from relay_engine import addresses, approvals, errors, header, slips, store_layout, store_steps, submit
from relay_engine.api_protocol import ComponentRefusal, SeatBinding
from relay_engine.api_sessions import BindingUnavailable, require_current_binding, seat_address
from relay_engine.api_writer import JobOutcome, ReceiverRequired, StorePort, TransferJob, WriterUnavailable
from relay_engine.store_evidence import Capture, LedgerEvidence
from relay_engine.submit import SeatRef, SubmitContext, TableDirectory, party_columns


@dataclass(frozen=True)
class ServiceContext:
    port: StorePort
    clock: Callable[[], int]
    store_root: str
    project_id: str

    def submit_context(self, conn: sqlite3.Connection, project_id: str,
                       sender: SeatRef, submission_key: str, *,
                       sender_check: Callable[[sqlite3.Connection], None] | None = None,
                       in_transfer: bool = False,
                       hook_state: submit.HookState | None = None,
                       ) -> SubmitContext:
        party_seat_id, party_special = party_columns(sender.seat_id)
        capture = Capture('snapshot', 'host-observed', party_seat_id, party_special, None)
        return SubmitContext(sender=sender, git_state=None, now_ms=self.clock,
            directory=TableDirectory(conn, project_id), submission_key=submission_key,
            after_admit=slips.on_admitted, after_admit_writes=slips.AFTER_ADMIT_WRITES,
            after_admit_reads_denied=slips.AFTER_ADMIT_READS_DENIED,
            store=LedgerEvidence(conn, self.store_root, project_id, capture),
            sender_check=sender_check, after_rollback=slips.after_rollback, hook_state=hook_state)


def sender_ref(conn: sqlite3.Connection, binding: SeatBinding) -> SeatRef:
    address = seat_address(conn, binding.seat_id)
    cursor = conn.execute('SELECT s.role,t.id,t.project_id FROM seats s'
        ' JOIN team_instances t ON t.id=s.team_instance_id WHERE s.id=?', (binding.seat_id,))
    try:
        role, team_instance_id, project_id = cursor.fetchone()
    finally:
        cursor.close()
    return SeatRef(binding.seat_id, address, role, team_instance_id, project_id)


def map_refusal(error: errors.EngineError) -> ComponentRefusal:
    code = error.code
    if code not in errors.ERRORS or re.fullmatch(r'E-[A-Z0-9-]{1,63}', code) is None:
        return ComponentRefusal('E_API_INTERNAL', 'handler_fault')
    if code == 'E-SUBMISSION-KEY-REUSED':
        return ComponentRefusal('E_API_CONFLICT', 'submission_key_reused')
    if code == 'E-SENDER-NOT-CURRENT':
        return ComponentRefusal('E_API_AUTH', error.params['reason'])
    if code == 'E-ADMISSION-HOOK':
        return ComponentRefusal('E_API_UNAVAILABLE', 'authority_unavailable')
    if code == 'E-ADMISSION-COMMIT':
        return ComponentRefusal('E_API_UNAVAILABLE', 'admission_not_stored')
    if code == 'E-ADMISSION-UNKNOWN':
        return ComponentRefusal('E_API_UNAVAILABLE', 'admission_unknown')
    return ComponentRefusal('E_API_ADMISSION', error.cls, {'engine_code': code})


@dataclass(frozen=True)
class _SubmitJob:
    context: ServiceContext
    args: Mapping
    binding: SeatBinding

    @property
    def files(self) -> frozenset[str]:
        return frozenset({self.context.port.ledger_file(self.context.project_id)})

    def run(self, conn):
        data = base64.b64decode(self.args['draft_base64'], validate=True)
        return _admitted_result(submit.submit(conn, self.context_for(conn), data))

    def context_for(self, conn, *, in_transfer=False, hook_state=None):
        try:
            sender = sender_ref(conn, self.binding)
        except ValueError as error:
            if str(error) != 'seat_address_unavailable':
                raise
            require_current_binding(conn, self.binding)
            raise
        return self.context.submit_context(conn, self.context.project_id, sender,
            self.args['submission_key'], sender_check=lambda current: require_current_binding(current, self.binding),
            in_transfer=in_transfer, hook_state=hook_state)


def _admitted_result(admitted):
    return {'relay_id': admitted.relay_id, 'handle': str(admitted.handle),
            'created_at': str(admitted.created_at_ms)}


def _route(conn, name):
    # The turn proxy deliberately denies PRAGMA. Only routing fields are needed.
    with closing(conn.execute('SELECT project_id,state FROM project_routes WHERE name=?',
                              (name,))) as cursor:
        row = cursor.fetchone()
    return row[0] if row and row[1] == 'active' else None


def _stopped(conn):
    with closing(conn.execute("SELECT project_id FROM engine_stops"
                              " WHERE scope='project' AND ended_at IS NULL")) as cursor:
        return {project for project, in cursor.fetchall()}


def _classify(port, sender, data):
    try:
        draft = header.parse(data)
    except errors.EngineError:
        return {}
    by_name = {}
    for field, role, group in (('TO', 'to', draft.to), ('CC', 'cc', draft.cc)):
        for address in group:
            name = addresses.parse_address(address).project
            if name:
                by_name.setdefault(name, ([], []))[0].append((address, field, role))
    for spelling in (draft.parent, *draft.answers):
        if spelling and (name := spelling.partition('@')[2]):
            by_name.setdefault(name, ([], []))[1].append(spelling)
    if not by_name:
        return {}

    def resolve(conn):
        foreign = {}
        for name, (targets, spellings) in by_name.items():
            project = _route(conn, name)
            if project not in (None, sender):
                foreign[project] = name, tuple(targets), tuple(spellings)
        return foreign

    return port.read_catalogue(resolve)


@dataclass
class AdmissionAttempt:
    project_id: str
    submission_key: str
    holder: submit.HookState | None
    custody: Literal['verified', 'unknown'] | None = None
    hook_reached: bool = False
    receipt: submit.Admitted | None = None
    refusal: errors.EngineError | None = None


def _attempt_context(conn, job, attempt):
    if attempt is None:
        return None
    if not isinstance(attempt.holder, submit.HookState):
        attempt.custody = 'unknown'
        return None
    ctx = job.context_for(conn, in_transfer=True, hook_state=attempt.holder)
    if ctx.hook_state is not attempt.holder:
        attempt.custody = 'unknown'
        return None
    attempt.custody = 'verified'
    return ctx


def _run_transfer(turn, job, data, foreign, *, attempt):
    ctx = _attempt_context(turn.sender, job, attempt)
    if ctx is None:
        return JobOutcome(False, None)

    from relay_engine import xproject

    sender = job.context.project_id
    for project, (name, _, _) in foreign.items():
        if _route(turn.catalogue, name) != project:
            raise submit.RouteChanged()
    stopped = _stopped(turn.catalogue)
    checks = {}
    for project in store_layout.declared_order(False, foreign):
        _, targets, spellings = foreign[project]

        def check(conn, project=project, targets=targets, spellings=spellings):
            return submit.check_project(conn, project, sender, job.binding.seat_id,
                                        targets, spellings, release=xproject.release)

        is_stopped = project in stopped
        proof = turn.read_receiver(project, 'required', check,
                                   route='stopped' if is_stopped else 'served')
        checks[project] = replace(proof, stopped=is_stopped)
    turn.open_sender_writes()
    recovery = attempt if ctx.after_rollback is not None else None
    result = submit.admit_in_turn(turn.sender, ctx, data, checks, recovery)
    if result is None:
        return JobOutcome(False, None)
    token = attempt.holder.token if isinstance(result, submit.Admitted) else None
    return JobOutcome(True, result, records=token)


@dataclass(frozen=True)
class FollowUpResult:
    answer: str | None = None
    refusal: errors.EngineError | None = None
    receipt: submit.Admitted | None = None
    custody: Literal['unknown'] | None = None
    unknown: bool = False


@dataclass(frozen=True)
class _FollowUpJob:
    job: _SubmitJob
    data: bytes
    attempt: AdmissionAttempt | None
    path: Literal['hook', 'commit', 'unwritten']

    @property
    def files(self) -> frozenset[str]:
        return self.job.files

    def run(self, conn):
        try:
            ctx = _attempt_context(conn, self.job, self.attempt)
            if ctx is None:
                return FollowUpResult(custody='unknown')
            conn.execute('BEGIN IMMEDIATE').close()
            if self.path == 'hook':
                error = self.attempt.refusal
                if error is None:
                    raise RuntimeError('missing transfer refusal')
            else:
                error = errors.error_for('E-ADMISSION-COMMIT', hook=submit._hook_name(ctx.after_admit))
            if self.path == 'commit':
                receipt = self.attempt.receipt
                with closing(conn.execute('SELECT 1 FROM relays WHERE id = ?', (receipt.relay_id,))) as cursor:
                    stored = cursor.fetchone() is not None
                if stored:
                    token = ctx.hook_state.token
                    if token is not None:
                        approvals.resolve_commit_raised(conn, token)
                    conn.execute('ROLLBACK').close()
                    return FollowUpResult(receipt=receipt)
            answer = submit._run_after_rollback(conn, ctx)
            if self.path != 'unwritten':
                submit._refusal_row(conn, ctx, self.data, ctx.now_ms(), error)
            approvals.commit(conn)
            submit._reservation_detail(error, answer, ctx)
            return FollowUpResult(answer=answer, refusal=error)
        except Exception:
            submit._rollback_if_open(conn)
            return FollowUpResult(unknown=True)
        except BaseException:
            try:
                submit._rollback_if_open(conn)
            except BaseException:
                pass
            raise


def _unknown_transfer(*, variant=None):
    # The public mapping deliberately does not expose internal branch details.
    raise errors.error_for('E-ADMISSION-UNKNOWN', variant=variant, hook=submit._hook_name(slips.on_admitted))


def _follow_up(job, data, attempt, path, *, variant=None):
    try:
        result = job.context.port.submit_callee(attempt.project_id, _FollowUpJob(job, data, attempt, path))
    except Exception:
        _unknown_transfer(variant=variant)
    if not isinstance(result, FollowUpResult) or result.unknown or result.custody == 'unknown':
        _unknown_transfer(variant=variant)
    if result.receipt is not None:
        return _admitted_result(result.receipt)
    if result.refusal is not None:
        raise result.refusal
    _unknown_transfer(variant=variant)


def _transfer_result(outcome):
    if outcome.commit:
        if isinstance(outcome.value, submit.TurnRefusal):
            raise outcome.value.error
        return _admitted_result(outcome.value)
    if outcome.fault in ('commit_unknown', 'stop_commit_unknown'):
        return ComponentRefusal('E_API_UNAVAILABLE', 'admission_unknown')
    if outcome.fault in ('commit_failed', 'stop_unwritten', 'receiver_required'):
        return ComponentRefusal('E_API_UNAVAILABLE', 'admission_not_stored')
    return ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')


def _answer_transfer(job, data, attempt, outcome=None, raised=None):
    if outcome is not None and outcome.commit:
        return _transfer_result(outcome)
    fault = outcome.fault if outcome is not None else None
    if (attempt is None or attempt.custody == 'unknown'
            or (outcome is not None and fault is None and not outcome.indeterminate
                and attempt.custody is None)):
        _unknown_transfer()
    if fault in ('commit_failed', 'commit_unknown', 'job_ended_transaction', 'rollback_failed'):
        if isinstance(outcome.value, BaseException) and not isinstance(outcome.value, Exception):
            raise outcome.value
    if not attempt.hook_reached:
        if raised is not None:
            raise raised
        return _transfer_result(outcome)
    if (outcome is not None and outcome.indeterminate and fault in ('job_ended_transaction', 'rollback_failed')
            or isinstance(raised, WriterUnavailable) and raised.reason == 'rollback_failed'):
        _unknown_transfer()
    if raised is None and fault is None and not outcome.indeterminate and attempt.refusal is not None:
        return _follow_up(job, data, attempt, 'hook')
    if fault in ('commit_failed', 'commit_unknown'):
        if attempt.receipt is None:
            _unknown_transfer()
        return _follow_up(job, data, attempt, 'commit',
                          variant='commit-unconfirmed' if fault == 'commit_unknown' else None)
    if fault in ('turn_violation', 'sender_not_opened') or raised is not None:
        return _follow_up(job, data, attempt, 'unwritten')
    if fault in ('stop_unwritten', 'stop_commit_unknown'):
        _unknown_transfer()
    return _transfer_result(outcome)


class SubmitService:
    def __init__(self, context: ServiceContext):
        self.context = context

    def run(self, args: Mapping, binding: SeatBinding) -> Mapping | ComponentRefusal:
        try:
            job = _SubmitJob(self.context, dict(args), binding)
            port, sender = self.context.port, self.context.project_id
            data = base64.b64decode(args['draft_base64'], validate=True)
            foreign = _classify(port, sender, data)
            if not foreign:
                return port.submit_callee(sender, job)

            def replay(handles):
                conn = handles[sender]
                return submit.replay_in_snapshot(conn, job.context_for(conn), data)

            prior = port.read_declared(store_steps.Declared(None, {sender: 'read'}), replay)
            if prior is not None:
                return _admitted_result(prior)
            holder = submit.HookState(ledger_path=port.ledger_file(sender))
            attempt = AdmissionAttempt(sender, args['submission_key'], holder)
            end = 'discarded'
            outcome = raised = None
            try:
                outcome = port.submit_transfer(TransferJob(
                    sender, lambda turn: _run_transfer(turn, job, data, foreign, attempt=attempt)))
                if outcome.commit and isinstance(outcome.value, submit.Admitted):
                    end = 'committed'
            except Exception as error:
                raised = error
            finally:
                approvals.end_turn(holder, end)
            return _answer_transfer(job, data, attempt, outcome, raised)
        except (ReceiverRequired, submit.RouteChanged):
            return ComponentRefusal('E_API_UNAVAILABLE', 'admission_not_stored')
        except errors.EngineError as error:
            return map_refusal(error)
        except (WriterUnavailable, BindingUnavailable, sqlite3.Error):
            return ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
        except Exception:
            return ComponentRefusal('E_API_INTERNAL', 'handler_fault')
