"""Wire contract and dispatch seam for host-session act lookup."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import time
import uuid
from typing import TYPE_CHECKING

from relay_engine import api_compose, api_definitions as d, api_protocol
from relay_engine import errors, strings
from relay_engine.api_principals import ServicePrincipal

if TYPE_CHECKING:
    from relay_engine.act_lookup import LedgerRows, ProbeRefused, SeatFind, Unavailable
    from relay_engine.api_writer import StorePort
    from relay_engine.api_submit import ServiceContext
    from relay_engine.slips import Answer


@dataclass(frozen=True)
class ActPort:
    find: Callable[..., SeatFind | ProbeRefused | api_protocol.ComponentRefusal]
    act: Callable[..., Answer | Unavailable | api_protocol.ComponentRefusal]


@dataclass(frozen=True)
class Scan:
    reads: tuple[LedgerRows, ...]
    unread: frozenset[str]


@dataclass(frozen=True)
class QueueEntry:
    """Stand-in for the supervision post contract on pre-supervision heads."""

    principal: ServicePrincipal
    call: str
    args: dict
    dedupe_key: str
    on_result: Callable[[object], None]


def monotonic_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def scan(port: StorePort, host: str, host_session_id: str, *, deadline_at_ms: int,
         clock_ms: Callable[[], int], exclude: str | None = None) -> Scan | ProbeRefused:
    from relay_engine import act_lookup, store_layout, store_steps
    from relay_engine.act_lookup import ProbeRefused
    from relay_engine.api_writer import UndeclaredFile, WriterUnavailable

    try:
        routes = port.read_catalogue(store_layout.project_routes)
    except WriterUnavailable:
        return ProbeRefused(frozenset())
    active = sorted((route for route in routes
                     if route.state == 'active' and route.project_id != exclude),
                    key=lambda route: route.project_id)
    reads = []
    unread = set()
    for index, route in enumerate(active):
        if clock_ms() > deadline_at_ms:
            return ProbeRefused(frozenset(item.project_id for item in active[index:]))
        project = route.project_id
        declared = store_steps.Declared(catalogue=None, ledgers={project: 'read'})

        def read(conns):
            return act_lookup.read_ledger(conns[project], project, route.name, host, host_session_id)

        try:
            reads.append(port.read_declared(declared, read))
        except (WriterUnavailable, store_layout.LayoutFault, UndeclaredFile):
            unread.add(project)
        except errors.EngineError as exc:
            if exc.code != 'E-SCHEMA-MISMATCH':
                raise
            unread.add(project)
    return Scan(tuple(reads), frozenset(unread))


def probe(port: StorePort, host: str, host_session_id: str, record_seat_id: str | None, *,
          deadline_at_ms: int, clock_ms: Callable[[], int]) -> SeatFind | ProbeRefused:
    from relay_engine import act_lookup
    from relay_engine.act_lookup import ProbeRefused

    result = scan(port, host, host_session_id, deadline_at_ms=deadline_at_ms, clock_ms=clock_ms)
    if isinstance(result, ProbeRefused):
        return result
    return act_lookup.decide(result.reads, result.unread, record_seat_id)


class _NoticePostRefused(Exception):
    pass


def _notice_diagnostic(subkind: str, code: str) -> None:
    try:
        strings.report_diagnostic(_NoticePostRefused(subkind, code))
    except Exception:
        # A failed diagnostics sink cannot change a lookup answer.
        pass


def _log_refusal(subkind: str, result: object) -> None:
    if isinstance(result, api_protocol.ComponentRefusal):
        _notice_diagnostic(subkind, result.code)


def post_notice(post: Callable[[QueueEntry], bool], found: SeatFind,
                host: str, host_session_id: str, record_seat_id: str | None) -> None:
    if found.form == 'unanswerable':
        subkind = 'seat_ambiguous'
        pins = {}
        key_fields = {'host': host}
        subject = host
    elif (record_seat_id is None and found.seat_id is not None
          and found.form in {'seat', 'not-current'}):
        subkind = 'seat_record_missing'
        pins = {'seat_id': found.seat_id}
        key_fields = pins
        subject = found.seat_id
    else:
        return
    digest = hashlib.sha256(host_session_id.encode('utf-8')).hexdigest()
    entry = QueueEntry(
        principal=ServicePrincipal('act_lookup'), call='raise',
        args=dict(kind='notice', subkind=subkind, project_id=None, actor_address=None,
                  condition_key=key_fields | {'session_digest': digest}, pins=pins,
                  operation_key=str(uuid.uuid4()), texts={'sentence': subkind}),
        dedupe_key=f'{subkind}:{subject}:{digest}',
        on_result=lambda value: _log_refusal(subkind, value),
    )
    # The enqueue contract is nonblocking; a full or unavailable queue never
    # changes the probe result or causes a retry here.
    try:
        if post(entry) is False:
            _notice_diagnostic(subkind, 'post_refused')
    except Exception:
        _notice_diagnostic(subkind, 'post_refused')


def _runtime_not_ready():
    return api_protocol.ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')


def _missing_notice_post(entry: QueueEntry) -> bool:
    return False


def act_port_factory(ctx: ServiceContext) -> ActPort:
    from relay_engine import act_lookup, store_layout
    from relay_engine.act_lookup import ProbeRefused
    from relay_engine.api_writer import WriterUnavailable

    post = getattr(ctx, 'post', _missing_notice_post)

    def find(host, session, record, *, deadline_at_ms):
        found = probe(ctx.port, host, session, record, deadline_at_ms=deadline_at_ms,
                      clock_ms=monotonic_ms)
        if not isinstance(found, ProbeRefused):
            post_notice(post, found, host, session, record)
        return found

    def act(found, common_dir, effect, *, host, host_session_id, deadline_at_ms):
        try:
            def read_catalogue(conn):
                route = act_lookup.match_checkout(conn, common_dir)
                if route is None or route.project_id != found.project_id:
                    return route, False
                stopped = any(stop.scope == 'store' or stop.project_id == route.project_id
                              for stop in store_layout.open_stops(conn))
                return route, stopped

            route, stopped = ctx.port.read_catalogue(read_catalogue)

            def submit():
                files = frozenset({ctx.port.ledger_file(route.project_id)})
                job = act_lookup.ActJob(files, found, route, effect, host, host_session_id,
                                        deadline_at_ms, monotonic_ms, ctx.clock())
                outcome = ctx.port.submit_callee(route.project_id, job)
                return act_lookup._late_job().value if outcome.indeterminate else outcome.value

            return act_lookup.act_answer(found, route, stopped, submit)
        except WriterUnavailable:
            return act_lookup._late_job().value

    return ActPort(find, act)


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
    from relay_engine import slips
    from relay_engine.act_lookup import Unavailable

    if isinstance(answer, Unavailable):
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
        return _runtime_not_ready()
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
                          pr=None if pr is None else int(pr), head=effect_args['head'],
                          target=effect_args['target'] if effect_args['kind'] == 'pr-merge' else None)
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
