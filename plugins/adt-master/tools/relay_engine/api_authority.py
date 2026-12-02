"""Authority's terminal-only restore hold operation and Store writer adapter."""
from collections.abc import Callable
from dataclasses import dataclass

from relay_engine import api_compose, api_definitions as d
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.api_protocol import ComponentRefusal
from relay_engine.seal_types import require_canonical_id


END_HOLD = 'authority.end-hold'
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


class _AuthorityPort:
    def __init__(self, context):
        self._port = context.port
        self._clock = context.clock

    def terminal_registrations(self):
        return ((RELEASE_PURPOSE, self.end_hold, 32),)

    def end_hold(self, principal, args):
        from relay_engine import approvals
        from relay_engine.api_writer import WriterUnavailable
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
            if error.cause == 'authority.reservation-unresolved':
                return ComponentRefusal('E_API_ADMISSION', 'policy',
                                        {'engine_code': UNRESOLVED_RESERVATION})
            raise
        if outcome.indeterminate or outcome.fault is not None:
            return ComponentRefusal('E_API_INTERNAL', 'handler_fault')
        return outcome.value


def _end_hold(args, principal, port):
    return port.end_hold(principal, args)


def authority_component():
    ref = d.TypeRef
    error = ref('ApiError')
    args = d.TypeDef('AuthorityEndHoldArgs', d.Record((d.FieldDef('project_id', ref('OpaqueId')),)))
    outcome = d.TypeDef('AuthorityEndHoldOutcome', d.LiteralSet(('ended', 'not-held')))
    done = d.TypeDef('AuthorityEndHoldResult', d.Record((d.FieldDef('outcome', ref(outcome.name)),)))
    operation = d.OperationDef(END_HOLD, ref(args.name), ref(done.name), error,
                               'operator', 'operator_confirmed_act', 'none', 'none')
    return api_compose.ApiComponent('authority', d.DefinitionGraph((args, outcome, done), (operation,), error),
                                    {END_HOLD: _end_hold}, _AuthorityPort)
