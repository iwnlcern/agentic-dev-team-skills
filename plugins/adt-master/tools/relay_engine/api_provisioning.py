"""Generator-safe seat provisioning definitions and handlers."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Protocol, TYPE_CHECKING

from relay_engine import api_definitions as d

if TYPE_CHECKING:
    from relay_engine.api_protocol import ComponentRefusal, SeatBinding


class ProvisioningPort(Protocol):
    def issue(self, args: Mapping, binding: SeatBinding) -> Mapping | ComponentRefusal: ...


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
    operations = (d.OperationDef('seat.issue', ref('SeatIssueArgs'), ref('SeatIssueResult'),
                                 error, 'seat_session', 'seat_provision', 'read_repeat', 'none'),)
    return d.DefinitionGraph(types, operations, error)


def _issue(args, binding, port):
    return port.provisioning.issue(args, binding)


def provisioning_handlers() -> Mapping[str, Callable]:
    return {'seat.issue': _issue}
