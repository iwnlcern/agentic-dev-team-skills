"""Generator-safe seat provisioning definitions and handlers."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Protocol, TYPE_CHECKING

from relay_engine import api_definitions as d

if TYPE_CHECKING:
    from relay_engine.api_principals import OperatorPrincipal
    from relay_engine.api_protocol import ComponentRefusal, SeatBinding


class ProvisioningPort(Protocol):
    def claim(self, args: Mapping) -> Mapping | ComponentRefusal: ...
    def issue(self, args: Mapping, binding: SeatBinding) -> Mapping | ComponentRefusal: ...
    def replace(self, args: Mapping, binding: SeatBinding) -> Mapping | ComponentRefusal: ...
    def replace_top(self, args: Mapping, principal: OperatorPrincipal) -> Mapping | ComponentRefusal: ...


def provisioning_definitions() -> d.DefinitionGraph:
    ref = d.TypeRef
    error = ref('ApiError')
    def record(name, fields):
        return d.TypeDef(name, d.Record(tuple(d.FieldDef(key, ref(kind)) for key, kind in fields)))
    request = (('seat_address', 'OpaqueId'), ('skill', 'ProvisioningSkill'),
               ('boot_relay_id', 'OpaqueId'), ('key_id', 'OpaqueId'))
    result = (('seat_address', 'OpaqueId'), ('key_path', 'Utf8'), ('boot_path', 'Utf8'))
    types = (d.TypeDef('ProvisioningSkill',
                       d.String('[a-z0-9][a-z0-9-]{0,63}:[a-z0-9][a-z0-9-]{0,63}', 3, 129)),
             record('SeatIssueArgs', request), record('SeatIssueResult', result))
    types += (
        d.TypeDef('SeatClaimRole', d.LiteralSet((
            'master-planner', 'domain-planner', 'orchestrator-planner', 'planner'))),
        d.TypeDef('SeatClaimArgs', d.Record((
            d.FieldDef('role', ref('SeatClaimRole')), d.FieldDef('project', ref('OpaqueId')),
            d.FieldDef('team', ref('OpaqueId')), d.FieldDef('parent', ref('OpaqueId'), optional=True),
            d.FieldDef('key_id', ref('OpaqueId')),
        ))),
        record('SeatClaimResult', (('seat_address', 'OpaqueId'), ('key_path', 'Utf8'))),
        record('SeatReplaceTopArgs', (('seat_address', 'OpaqueId'), ('key_id', 'OpaqueId'))),
        record('SeatReplaceTopResult', (('seat_address', 'OpaqueId'), ('key_path', 'Utf8'))),
    )
    operations = (
        d.OperationDef('seat.issue', ref('SeatIssueArgs'), ref('SeatIssueResult'),
                       error, 'seat_session', 'seat_provision', 'read_repeat', 'none'),
        d.OperationDef('seat.claim', ref('SeatClaimArgs'), ref('SeatClaimResult'),
                       error, 'unsigned', 'seat_provision', 'read_repeat', 'none'),
        d.OperationDef('seat.replace', ref('SeatIssueArgs'), ref('SeatIssueResult'),
                       error, 'seat_session', 'seat_provision', 'read_repeat', 'none'),
        d.OperationDef('seat.replace-top', ref('SeatReplaceTopArgs'), ref('SeatReplaceTopResult'),
                       error, 'operator', 'seat_provision', 'read_repeat', 'none'),
    )
    return d.DefinitionGraph(types, operations, error)


def _issue(args, binding, port):
    return port.provisioning.issue(args, binding)


def _claim(args, _principal, port):
    return port.provisioning.claim(args)


def _replace(args, binding, port):
    return port.provisioning.replace(args, binding)


def _replace_top(args, principal, port):
    return port.provisioning.replace_top(args, principal)


def provisioning_handlers() -> Mapping[str, Callable]:
    return {'seat.issue': _issue, 'seat.claim': _claim,
            'seat.replace': _replace, 'seat.replace-top': _replace_top}
