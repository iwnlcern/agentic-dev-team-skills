"""Service-owned relay admission identity and context construction."""
import base64
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
import re
import sqlite3
from typing import Literal

from relay_engine import addresses, approvals, errors, header, refs, slips, store_layout, store_steps, submit
from relay_engine.api_protocol import ComponentRefusal, SeatBinding
from relay_engine.api_sessions import BindingUnavailable, require_current_binding, seat_address
from relay_engine.api_writer import JobOutcome, ReceiverRequired, StorePort, TransferJob, WriterUnavailable, rolled_back
from relay_engine.store_evidence import Capture, LedgerEvidence
from relay_engine.submit import SeatRef, SubmitContext, TableDirectory, party_columns


@dataclass(frozen=True)
class ServiceContext:
    port: StorePort
    clock: Callable[[], int]
    store_root: str
    delivery_store_id: str | None = dataclass_field(default=None, kw_only=True)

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
class _LocalResult:
    receipt: submit.Admitted
    issuance: dict | None


@dataclass(frozen=True)
class _SubmitJob:
    context: ServiceContext
    args: Mapping
    binding: SeatBinding
    reports_slip: bool = False

    @property
    def files(self) -> frozenset[str]:
        return frozenset({self.context.port.ledger_file(self.binding.project_id)})

    def run(self, conn):
        data = base64.b64decode(self.args['draft_base64'], validate=True)
        if not self.reports_slip:
            return _admitted_result(submit.submit(conn, self.context_for(conn), data))
        holder = slips.IssuanceHookState(ledger_path=self.context.port.ledger_file(self.binding.project_id))
        receipt = submit.submit(conn, self.context_for(conn, hook_state=holder), data)
        return _LocalResult(receipt, holder.issuance)

    def context_for(self, conn, *, in_transfer=False, hook_state=None):
        try:
            sender = sender_ref(conn, self.binding)
        except ValueError as error:
            if str(error) != 'seat_address_unavailable':
                raise
            require_current_binding(conn, self.binding)
            raise
        return self.context.submit_context(conn, self.binding.project_id, sender,
            self.args['submission_key'], sender_check=lambda current: require_current_binding(current, self.binding),
            in_transfer=in_transfer, hook_state=hook_state)


def _admitted_result(admitted, issuance=None):
    result = {'relay_id': admitted.relay_id, 'handle': str(admitted.handle),
              'created_at': str(admitted.created_at_ms)}
    if issuance is not None:
        result['slip'] = issuance
    return result


def _read_issuance(conn, receipt):
    try:
        return slips.issuance_outcome(conn, receipt.relay_id)
    except Exception:
        # The existing receipt has already established success.
        return {'kind': 'unread'}


def _read_local_replay(port, sender, receipt):
    try:
        return port.read_declared(store_steps.Declared(None, {sender: 'read'}),
                                  lambda handles: _read_issuance(handles[sender], receipt))
    except Exception:
        return {'kind': 'unread'}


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
        return {}, False
    reports_slip = draft.kind == 'IMPL' and draft.needs == 'act'
    by_name = {}
    for field, role, group in (('TO', 'to', draft.to), ('CC', 'cc', draft.cc)):
        for address in group:
            name = addresses.parse_address(address).project
            if name:
                by_name.setdefault(name, ([], []))[0].append((address, field, role))
    relay_refs = []
    for spelling in draft.refs:
        try:
            reference = refs.parse_ref(spelling)
        except errors.EngineError:
            continue  # Admission owns REF spelling errors and their order.
        if reference.kind == 'relay':
            relay_refs.append(spelling)
    for spelling in (draft.parent, *draft.answers, *relay_refs):
        if spelling and (name := spelling.partition('@')[2]):
            by_name.setdefault(name, ([], []))[1].append(spelling)
    if not by_name:
        return {}, reports_slip

    def resolve(conn):
        foreign = {}
        for name, (targets, spellings) in by_name.items():
            project = _route(conn, name)
            if project not in (None, sender):
                foreign[project] = name, tuple(targets), tuple(spellings)
        return foreign

    return port.read_catalogue(resolve), reports_slip


@dataclass
class AdmissionAttempt:
    project_id: str
    submission_key: str
    holder: submit.HookState | None
    custody: Literal['verified', 'unknown'] | None = None
    hook_reached: bool = False
    receipt: submit.Admitted | None = None
    refusal: errors.EngineError | None = None
    replay_issuance: dict | None = None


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

    sender = job.binding.project_id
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
    if (isinstance(result, submit.Admitted) and job.reports_slip
            and attempt.holder.issuance is None):
        # A racing replay reached the existing sender turn, but ran no hook.
        attempt.replay_issuance = _read_issuance(turn.sender, result)
    return JobOutcome(True, result, records=token)


@dataclass(frozen=True)
class FollowUpResult:
    answer: str | None = None
    refusal: errors.EngineError | None = None
    receipt: submit.Admitted | None = None
    issuance: dict | None = None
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
                    issuance = _read_issuance(conn, receipt) if self.job.reports_slip else None
                    conn.execute('ROLLBACK').close()
                    return FollowUpResult(receipt=receipt, issuance=issuance)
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
        return _admitted_result(result.receipt, result.issuance)
    if result.refusal is not None:
        raise result.refusal
    _unknown_transfer(variant=variant)


def _receiver_refusal(error):
    if isinstance(error, ReceiverRequired) and error.reason in ('held', 'rollback_failed', 'ledger_unproved'):
        return ComponentRefusal('E_API_UNAVAILABLE', 'receiver_unavailable')
    return ComponentRefusal('E_API_UNAVAILABLE', 'admission_not_stored')


def _transfer_result(outcome, issuance=None):
    if outcome.commit:
        if isinstance(outcome.value, submit.TurnRefusal):
            raise outcome.value.error
        return _admitted_result(outcome.value, issuance)
    if outcome.fault in ('commit_unknown', 'stop_commit_unknown'):
        return ComponentRefusal('E_API_UNAVAILABLE', 'admission_unknown')
    if outcome.fault == 'receiver_required':
        return _receiver_refusal(outcome.value)
    if outcome.fault in ('commit_failed', 'stop_unwritten'):
        return ComponentRefusal('E_API_UNAVAILABLE', 'admission_not_stored')
    return ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')


def _answer_transfer(job, data, attempt, outcome=None, raised=None):
    if outcome is not None and outcome.commit:
        issuance = None
        if job.reports_slip and attempt is not None and isinstance(outcome.value, submit.Admitted):
            issuance = attempt.holder.issuance
            if issuance is None:
                issuance = attempt.replay_issuance
        return _transfer_result(outcome, issuance)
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
            if isinstance(raised, approvals.RecordsFault) and rolled_back(raised):
                refusal = approvals.records_refusal(raised, job.binding.project_id)
                if refusal is not None:
                    raise refusal from raised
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
        from relay_engine.delivery_state import notify_admitted

        result = self._run(args, binding)
        store_id = self.context.delivery_store_id
        if store_id is not None and not isinstance(result, ComponentRefusal):
            # Admission is already durable. A wake is only a hint to waiters.
            try:
                notify_admitted(store_id, binding.project_id)
            except Exception:
                pass
        return result

    def _run(self, args: Mapping, binding: SeatBinding) -> Mapping | ComponentRefusal:
        try:
            port, sender = self.context.port, binding.project_id
            data = base64.b64decode(args['draft_base64'], validate=True)
            foreign, reports_slip = _classify(port, sender, data)
            job = _SubmitJob(self.context, dict(args), binding, reports_slip)
            if not foreign:
                result = port.submit_callee(sender, job)
                if not reports_slip:
                    return result
                issuance = result.issuance
                if issuance is None:
                    issuance = _read_local_replay(port, sender, result.receipt)
                return _admitted_result(result.receipt, issuance)

            def replay(handles):
                conn = handles[sender]
                receipt = submit.replay_in_snapshot(conn, job.context_for(conn), data)
                if receipt is None:
                    return None
                issuance = _read_issuance(conn, receipt) if reports_slip else None
                return _admitted_result(receipt, issuance)

            prior = port.read_declared(store_steps.Declared(None, {sender: 'read'}), replay)
            if prior is not None:
                return prior
            holder = slips.IssuanceHookState(ledger_path=port.ledger_file(sender))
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
        except ReceiverRequired as error:
            return _receiver_refusal(error)
        except submit.RouteChanged:
            return ComponentRefusal('E_API_UNAVAILABLE', 'admission_not_stored')
        except errors.EngineError as error:
            return map_refusal(error)
        except (WriterUnavailable, BindingUnavailable, sqlite3.Error):
            return ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
        except Exception:
            return ComponentRefusal('E_API_INTERNAL', 'handler_fault')
