"""Wire contract and dispatch seam for host-session act lookup."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from relay_engine import api_compose, api_definitions as d, api_protocol

if TYPE_CHECKING:
    from relay_engine.act_lookup import ProbeRefused, SeatFind, Unavailable
    from relay_engine.api_submit import ServiceContext
    from relay_engine.slips import Answer


@dataclass(frozen=True)
class ActPort:
    find: Callable[..., SeatFind | ProbeRefused | api_protocol.ComponentRefusal]
    act: Callable[..., Answer | Unavailable | api_protocol.ComponentRefusal]


def _unwired(*_args, **_kwargs):
    return api_protocol.ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')


def act_port_factory(_ctx: ServiceContext) -> ActPort:
    # Store-backed lookup and job submission are wired together in Task 5.
    return ActPort(_unwired, _unwired)


def seat_find_answer(found: SeatFind) -> dict:
    if found.form == 'seat':
        return dict(kind='seat', seat_id=found.seat_id, seat_address=found.seat_address,
                    project_id=found.project_id, project_name=found.project_name)
    if found.form == 'not-current':
        if (found.cause == 'project-unreadable') != (found.project_id is not None):
            raise ValueError('invalid_unread_project')
        return dict(kind='not-current', cause=found.cause, project_id=found.project_id)
    return dict(kind=found.form)


def act_answer_wire(answer: Answer | Unavailable) -> dict:
    from relay_engine import act_lookup, errors, slips

    if isinstance(answer, act_lookup.Unavailable):
        return dict(outcome=answer.outcome, code=answer.code, reason=answer.reason,
                    unblocker=None, remedy=answer.remedy, slip_id=None, revision=None)
    revision = answer.revision
    if revision is not None and type(revision) is not int:
        raise TypeError('invalid_revision')
    code = answer.code
    if code is not None and code not in slips.ANSWER_CODES:
        raise KeyError(code)
    remedy = errors.authority_remedy(code) if code is not None else None
    return dict(outcome=answer.outcome, code=answer.code, reason=answer.reason,
                unblocker=answer.unblocker, remedy=remedy, slip_id=answer.slip_id,
                revision=None if revision is None else str(revision))


def _seat_find(args, _principal, port: ActPort):
    from relay_engine.act_lookup import ProbeRefused

    found = port.find(args['host'], args['host_session_id'], args['record_seat_id'],
                      deadline_at_ms=int(args['deadline_at_ms']))
    if isinstance(found, api_protocol.ComponentRefusal):
        return found
    if isinstance(found, ProbeRefused):
        return _unwired()
    return seat_find_answer(found)


def _act(args, _principal, port: ActPort):
    from relay_engine import act_lookup, slips

    host, session = args['host'], args['host_session_id']
    deadline = int(args['deadline_at_ms'])
    found = port.find(host, session, args['seat_id'], deadline_at_ms=deadline)
    if isinstance(found, api_protocol.ComponentRefusal):
        return found
    if isinstance(found, act_lookup.ProbeRefused) or found.form == 'unanswerable':
        code = 'seat-found-unavailable'
        return act_answer_wire(act_lookup.Unavailable(code, *slips.unavailable_words(code)))
    if (found.form != 'seat' or found.seat_id != args['seat_id']
            or found.project_id != args['project_id']):
        if found.form == 'not-current':
            cause, project_id = found.cause, found.project_id
        elif found.form == 'no-seat':
            cause, project_id = 'record-without-row', None
        else:
            cause, project_id = 'record-other-seat', None
        reason, remedy = slips.session_not_current_words(cause, project_id)
        answer = slips.Answer('held', 'authority.session-not-current', reason, 'operator', None, None)
        result = act_answer_wire(answer)
        if cause == 'project-unreadable':
            result['remedy'] = remedy
        return result

    effect_args = args['effect']
    pr = effect_args['pr']
    effect = slips.Effect(kind=effect_args['kind'], repository_id=None, ref=effect_args['ref'],
                          pr=None if pr is None else int(pr), head=effect_args['head'])
    answer = port.act(found, args['git_common_dir'], effect, host=host,
                      host_session_id=session, deadline_at_ms=deadline)
    if isinstance(answer, api_protocol.ComponentRefusal):
        return answer
    return act_answer_wire(answer)


def _definitions() -> d.DefinitionGraph:
    ref = d.TypeRef

    def named(name, shape):
        return d.TypeDef('ActLookup' + name, shape)

    def record(name, *fields):
        return named(name, d.Record(tuple(d.FieldDef(key, ref(kind)) for key, kind in fields)))

    types = (
        named('Host', d.LiteralSet(('claude-code', 'codex'))),
        named('HostSessionId', d.String(r'[^\x00]+', 1, 256)),
        named('EffectKind', d.LiteralSet(('commit', 'pr-merge'))),
        named('OptionalUtf8', d.Nullable(ref('Utf8'))),
        named('OptionalUInt64', d.Nullable(ref('UInt64'))),
        named('OptionalOpaqueId', d.Nullable(ref('OpaqueId'))),
        record('EffectArgs', ('kind', 'ActLookupEffectKind'), ('ref', 'Utf8'),
               ('head', 'ActLookupOptionalUtf8'), ('pr', 'ActLookupOptionalUInt64'),
               ('target', 'ActLookupOptionalUtf8')),
        record('SeatFindArgs', ('host', 'ActLookupHost'), ('host_session_id', 'ActLookupHostSessionId'),
               ('record_seat_id', 'ActLookupOptionalOpaqueId'), ('deadline_at_ms', 'UInt64')),
        record('ActArgs', ('effect', 'ActLookupEffectArgs'), ('git_common_dir', 'Utf8'),
               ('host', 'ActLookupHost'), ('host_session_id', 'ActLookupHostSessionId'),
               ('seat_id', 'OpaqueId'), ('project_id', 'OpaqueId'), ('deadline_at_ms', 'UInt64')),
        named('NoSeatKind', d.LiteralSet(('no-seat',))),
        named('SeatKind', d.LiteralSet(('seat',))),
        named('NotCurrentKind', d.LiteralSet(('not-current',))),
        named('UnanswerableKind', d.LiteralSet(('unanswerable',))),
        named('NotCurrentCause', d.LiteralSet(('ended', 'not-occupant', 'stood-down', 'team-closed',
                                             'record-other-seat', 'record-without-row', 'project-unreadable'))),
        record('NoSeat', ('kind', 'ActLookupNoSeatKind')),
        record('Seat', ('kind', 'ActLookupSeatKind'), ('seat_id', 'OpaqueId'),
               ('seat_address', 'Utf8'), ('project_id', 'OpaqueId'), ('project_name', 'Utf8')),
        record('NotCurrent', ('kind', 'ActLookupNotCurrentKind'), ('cause', 'ActLookupNotCurrentCause'),
               ('project_id', 'ActLookupOptionalOpaqueId')),
        record('Unanswerable', ('kind', 'ActLookupUnanswerableKind')),
        named('SeatFindResult', d.TaggedUnion('kind', (ref('ActLookupNoSeat'), ref('ActLookupSeat'),
                    ref('ActLookupNotCurrent'), ref('ActLookupUnanswerable')))),
        named('Outcome', d.LiteralSet(('allow', 'deny', 'held', 'unavailable'))),
        record('Answer', ('outcome', 'ActLookupOutcome'), ('code', 'ActLookupOptionalUtf8'),
               ('reason', 'ActLookupOptionalUtf8'), ('unblocker', 'ActLookupOptionalUtf8'),
               ('remedy', 'ActLookupOptionalUtf8'), ('slip_id', 'ActLookupOptionalOpaqueId'),
               ('revision', 'ActLookupOptionalUInt64')),
    )
    error = ref('ApiError')
    operations = (
        d.OperationDef('seat.find', ref('ActLookupSeatFindArgs'), ref('ActLookupSeatFindResult'),
                       error, 'unsigned', 'pure_observation', 'read_repeat', 'none'),
        d.OperationDef('authority.act', ref('ActLookupActArgs'), ref('ActLookupAnswer'),
                       error, 'unsigned', 'authority_act', 'none', 'none'),
    )
    return d.DefinitionGraph(types, operations, error)


def act_component() -> api_compose.ApiComponent:
    return api_compose.ApiComponent('act', _definitions(), {'seat.find': _seat_find, 'authority.act': _act},
                                    act_port_factory)
