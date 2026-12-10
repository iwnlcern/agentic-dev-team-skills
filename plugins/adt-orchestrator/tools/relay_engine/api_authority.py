"""Authority API operations and their Store writer jobs."""
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from relay_engine import api_compose, api_definitions as d
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.api_protocol import ComponentRefusal
from relay_engine.seal_types import require_canonical_id


END_HOLD = 'authority.end-hold'
PR_CLAIM = 'authority.pr-claim'
PR_SLIP_REQUEST = 'authority.pr-slip-request'
RELEASE_PURPOSE = 'authority.release_restore'
UNRESOLVED_RESERVATION = 'E-AUTHORITY-RESERVATION-UNRESOLVED'


@dataclass(frozen=True)
class _ReleaseJob:
    project_id: str
    files: frozenset[str]
    clock: Callable[[], int]

    def settle_prior(self, conn):
        from relay_engine import approvals, lifecycle_outbox
        from relay_engine.api_writer import JobOutcome

        chain = approvals._current_chain(conn, self.project_id)
        settlement = approvals.settle_open(conn, self.project_id, chain)
        if settlement.outcome == 'question':
            raise approvals.RecordsFault('authority.reservation-unresolved')
        if settlement.outcome == 'nothing-open':
            return JobOutcome(False, 'nothing-open')
        approvals.note_settlement(conn, self.project_id, chain)
        groups = {}
        for entry in settlement.entries:
            groups.setdefault((entry.runtime_instance_id, entry.transaction), []).append(
                lifecycle_outbox.SettledEvent(entry.number, entry.kind, entry.subject))
        committed_at_ms = self.clock()
        for (instance, ordinal), events in groups.items():
            lifecycle_outbox.append_settlement_row(
                conn, project_id=self.project_id, chain_id=chain,
                outcome='finished' if settlement.outcome == 'rolled-forward' else 'undone',
                occasion='start', runtime_instance_id=instance, transaction_ordinal=ordinal,
                events=events, committed_at_ms=committed_at_ms)
        return JobOutcome(True, settlement.outcome)

    def run(self, conn):
        from relay_engine import restore_cancel
        from relay_engine.api_writer import JobOutcome

        restore_cancel.release_in_transaction(
            conn, self.project_id, 'operator', self.clock(), surface='terminal')
        return JobOutcome(True, {'outcome': 'ended'})


@dataclass(frozen=True)
class _PrJob:
    operation: str
    args: Mapping
    binding: object
    clock: Callable[[], int]
    custody: object

    @property
    def files(self):
        return frozenset({self.custody.ledger_path})

    def run(self, conn):
        from relay_engine import errors, merges, submit
        from relay_engine.api_sessions import require_current_binding
        from relay_engine.api_submit import sender_ref
        from relay_engine.api_writer import JobOutcome

        args = self.args
        before = conn.total_changes
        require_current_binding(conn, self.binding)
        now_ms = self.clock()
        if self.operation == PR_CLAIM:
            ctx = submit.SubmitContext(sender_ref(conn, self.binding), None, lambda: now_ms,
                submit.TableDirectory(conn, self.binding.project_id), 'merge-claim',
                sender_check=lambda current: require_current_binding(current, self.binding))
            try:
                value = merges.claim_step(conn, ctx, args['repository_id'], int(args['pr']),
                    args['head'], args['head_branch'], args['target_branch'], now_ms,
                    custody=self.custody)
            except merges.MergeClaimRefused as refused:
                return JobOutcome(False, {'outcome': refused.code})
        else:
            try:
                answer = merges.request_step(conn, self.binding.seat_id, args['claim_id'],
                                             now_ms, custody=self.custody)
            except merges.MergeRequestRefused as refused:
                return JobOutcome(False, {'outcome': refused.code})
            value = {'decision': answer.outcome, 'code': answer.code,
                     'remedy': errors.authority_remedy(answer.code) if answer.code else None}
            if answer.slip_id is not None:
                value['slip_id'] = answer.slip_id
        return JobOutcome(conn.total_changes != before, value)


class _AuthorityPort:
    def __init__(self, context):
        self._port = context.port
        self._clock = context.clock

    def pr_route(self, operation, binding, args):
        from relay_engine import approvals, errors, merges, submit
        from relay_engine.api_sessions import BindingUnavailable
        from relay_engine.api_submit import map_refusal
        from relay_engine.api_writer import WriterUnavailable, rolled_back
        from relay_engine.store_layout import LayoutFault

        if operation == PR_CLAIM and not 1 <= int(args['pr']) < 2**63:
            return ComponentRefusal('E_API_PROTOCOL', 'invalid_args')
        project = binding.project_id
        while True:
            outcome = None
            try:
                holder = submit.HookState(ledger_path=self._port.ledger_file(project))
                try:
                    outcome = self._port.submit(project, _PrJob(operation, args, binding,
                                                                self._clock, holder))
                finally:
                    approvals.end_turn(holder, 'committed' if outcome and outcome.commit
                                       else 'discarded')
            except (WriterUnavailable, BindingUnavailable, LayoutFault):
                return ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
            except errors.EngineError as error:
                return map_refusal(error)
            except approvals.RecordsFault as error:
                refusal = approvals.records_refusal(error, project) if rolled_back(error) else None
                if refusal is not None:
                    return map_refusal(refusal)
                raise
            if outcome.indeterminate:
                return ComponentRefusal('E_API_INTERNAL', 'handler_fault')
            if outcome.fault is not None:
                return ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
            if not isinstance(outcome.value, merges.ClaimStep):
                return outcome.value
            if outcome.value.outcome == 'claimed':
                return {'outcome': 'claimed', 'claim_id': outcome.value.claim_id}
            # The close has committed. Make the next claim in a new writer job.
            if not outcome.commit:
                return ComponentRefusal('E_API_INTERNAL', 'handler_fault')

    def terminal_registrations(self):
        return ((RELEASE_PURPOSE, self.end_hold, 32),)

    def end_hold(self, principal, args):
        from relay_engine import approvals
        from relay_engine.api_submit import map_refusal
        from relay_engine.api_writer import WriterUnavailable, rolled_back
        from relay_engine.store_layout import LayoutFault

        if not isinstance(principal, OperatorPrincipal) or principal.surface != 'terminal':
            return ComponentRefusal('E_API_AUTH', 'not_operator')
        if set(args) != {'project_id'}:
            return ComponentRefusal('E_API_PROTOCOL', 'invalid_args')
        try:
            project = require_canonical_id(args['project_id'])
        except ValueError:
            return ComponentRefusal('E_API_PROTOCOL', 'invalid_args')
        try:
            path = self._port.hold_release_file(project)
            outcome = self._port.submit_hold_release(
                project, _ReleaseJob(project, frozenset({path}), self._clock))
        except WriterUnavailable as error:
            if error.reason == 'project_not_restore_held':
                return {'outcome': 'not-held'}
            if error.reason == 'restore_hold_not_released':
                return ComponentRefusal('E_API_INTERNAL', 'handler_fault')
            return ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
        except LayoutFault as error:
            if error.cause == 'incumbent-hold':
                return ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
            return ComponentRefusal('E_API_INTERNAL', 'handler_fault')
        except approvals.RecordsFault as error:
            refusal = approvals.records_refusal(error, project) if rolled_back(error) else None
            if refusal is not None:
                return map_refusal(refusal)
            raise
        if outcome.indeterminate or outcome.fault is not None:
            return ComponentRefusal('E_API_INTERNAL', 'handler_fault')
        return outcome.value


def _end_hold(args, principal, port):
    return port.end_hold(principal, args)


def _pr_claim(args, binding, port):
    return port.pr_route(PR_CLAIM, binding, args)


def _pr_slip_request(args, binding, port):
    return port.pr_route(PR_SLIP_REQUEST, binding, args)


def authority_component():
    ref = d.TypeRef
    error = ref('ApiError')
    args = d.TypeDef('AuthorityEndHoldArgs', d.Record((d.FieldDef('project_id', ref('OpaqueId')),)))
    outcome = d.TypeDef('AuthorityEndHoldOutcome', d.LiteralSet(('ended', 'not-held')))
    done = d.TypeDef('AuthorityEndHoldResult', d.Record((d.FieldDef('outcome', ref(outcome.name)),)))
    operation = d.OperationDef(END_HOLD, ref(args.name), ref(done.name), error,
                               'operator', 'operator_confirmed_act', 'none', 'none')
    claim_text = d.TypeDef('AuthorityPrClaimText', d.String(r'[^\r\n\x00]+', 1, 4096))
    claim_args = d.TypeDef('AuthorityPrClaimArgs', d.Record((
        d.FieldDef('repository_id', ref('OpaqueId')), d.FieldDef('pr', ref('UInt64')),
        *(d.FieldDef(name, ref(claim_text.name)) for name in ('head', 'head_branch', 'target_branch')),
    )))
    claim_outcome = d.TypeDef('AuthorityPrClaimOutcome', d.LiteralSet((
        'claimed', 'not-planner', 'no-orchestrator', 'no-reviewer', 'reviewer-withheld',
        'head-branch-unbound', 'repository-unknown',
    )))
    claim_result = d.TypeDef('AuthorityPrClaimResult', d.Record((
        d.FieldDef('outcome', ref(claim_outcome.name)),
        d.FieldDef('claim_id', ref('OpaqueId'), optional=True),
    )))
    slip_args = d.TypeDef('AuthorityPrSlipRequestArgs', d.Record((
        d.FieldDef('claim_id', ref('OpaqueId')),
    )))
    decision = d.TypeDef('AuthorityPrSlipDecision', d.LiteralSet(('allow', 'deny', 'held')))
    answer_text = d.TypeDef('AuthorityPrSlipText', d.Nullable(ref('Utf8')))
    # A slip answer and an unknown-claim outcome have different discriminator fields.
    slip_outcome = d.TypeDef('AuthorityPrSlipUnknown', d.LiteralSet(('unknown-claim',)))
    slip_result = d.TypeDef('AuthorityPrSlipRequestResult', d.Record((
        d.FieldDef('decision', ref(decision.name), optional=True),
        d.FieldDef('code', ref(answer_text.name), optional=True),
        d.FieldDef('remedy', ref(answer_text.name), optional=True),
        d.FieldDef('slip_id', ref('OpaqueId'), optional=True),
        d.FieldDef('outcome', ref(slip_outcome.name), optional=True),
    )))
    pr_operations = (
        d.OperationDef(PR_CLAIM, ref(claim_args.name), ref(claim_result.name), error,
                       'seat_session', 'authority_act', 'none', 'none'),
        d.OperationDef(PR_SLIP_REQUEST, ref(slip_args.name), ref(slip_result.name), error,
                       'seat_session', 'authority_act', 'none', 'none'),
    )
    types = (args, outcome, done, claim_text, claim_args, claim_outcome, claim_result, slip_args, decision, answer_text,
             slip_outcome, slip_result)
    return api_compose.ApiComponent('authority',
        d.DefinitionGraph(types, (operation, *pr_operations), error),
        {END_HOLD: _end_hold, PR_CLAIM: _pr_claim, PR_SLIP_REQUEST: _pr_slip_request},
        _AuthorityPort)
