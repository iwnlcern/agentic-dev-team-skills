"""Delivery operations and the unsigned session-status read."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, NamedTuple

from relay_engine import delivery_state
from relay_engine.api_protocol import ComponentRefusal, SeatBinding

if TYPE_CHECKING:
    from relay_engine.api_writer import StorePort


_NOT_READY = ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
_INVALID_ARGS = ComponentRefusal('E_API_PROTOCOL', 'invalid_args')
_HANDLER_FAULT = ComponentRefusal('E_API_INTERNAL', 'handler_fault')
_NOT_A_RECIPIENT = ComponentRefusal('E_API_CONFLICT', 'not_a_recipient')
_CLAIM_NOT_HELD = ComponentRefusal('E_API_CONFLICT', 'claim_not_held')


class DeliveryBindingRefused(Exception):
    """A binding failure whose reason belongs to the delivery catalogue."""


def _exists(conn, statement, args):
    with closing(conn.execute(statement, args)) as cursor:
        return cursor.fetchone() is not None


def delivery_binding(conn, captured: SeatBinding) -> SeatBinding:
    from relay_engine.api_sessions import BindingNotCurrent, current_binding

    try:
        current = current_binding(conn, captured.session_id)
    except BindingNotCurrent as refusal:
        reason = refusal.reason
        if reason == 'seat_stood_down' and _exists(
                conn, 'SELECT 1 FROM team_instances WHERE id=? AND closed_at IS NOT NULL',
                (captured.team_instance_id,)):
            reason = 'team_closed'
        elif reason == 'session_not_current' and _exists(
                conn, 'SELECT 1 FROM seat_sessions WHERE seat_id=? AND ended_at IS NULL AND id<>?',
                (captured.seat_id, captured.session_id)):
            reason = 'session_replaced'
        raise DeliveryBindingRefused(reason) from None
    if current != captured:
        raise DeliveryBindingRefused('session_not_current')
    return current


class ForeignRow(NamedTuple):
    relay_id: str
    sender_address: str | None
    subject: str
    reoffer: bool
    source_project: str


class FeedPage(NamedTuple):
    """The local page fields, the foreign rows after them, and the opened keys to settle."""
    rows: list
    more: int
    newest_handle: int | None
    held: int | None
    operator_pending: int
    foreign_more: bool
    opened: tuple[tuple[str, str], ...]


def _source_faults():
    import sqlite3

    from relay_engine.api_writer import UndeclaredFile
    from relay_engine.store_layout import LayoutFault

    return (LayoutFault, UndeclaredFile, sqlite3.Error)


def _expected_faults():
    """The store faults the feed expects; any other exception is reported."""
    from relay_engine.api_writer import WriterUnavailable
    from relay_engine.errors import EngineError

    return (WriterUnavailable, EngineError, *_source_faults())


def expected_store_faults():
    """The store faults that the foreign readers expect, for callers outside this module."""
    return _expected_faults()


def _diagnose(error):
    from relay_engine import strings

    try:
        strings.report_diagnostic(error)
    except Exception:
        pass


def read_foreign_source(store, source, fn, *, probe=None):
    """Read one source ledger under Store's outage rule (design r2 section 4 item 6).

    Returns (True, value), or (False, None) when only this source is dropped
    for this read. Raises ForeignSourceOutage when a store-wide refusal, from
    the source or from the catalogue probe, ends the foreign part. Faults that
    the feed does not expect are reported. probe replaces the catalogue read
    that classifies a source fault; a caller inside read_catalogue passes one
    that uses the catalogue connection it holds, since a nested read_catalogue
    is refused.
    """
    from relay_engine.api_writer import WriterUnavailable
    from relay_engine.queries import ForeignSourceOutage

    try:
        return True, store.read(source, fn)
    except WriterUnavailable as error:
        if error.reason != 'project_not_served':
            raise ForeignSourceOutage(error.reason) from error
        return False, None
    except _source_faults():
        try:
            if probe is None:
                store.read_catalogue(lambda _conn: None)
            else:
                probe()
        except _expected_faults() as error:
            raise ForeignSourceOutage(type(error).__name__) from error
        except Exception as error:
            _diagnose(error)
            raise ForeignSourceOutage(type(error).__name__) from error
        return False, None
    except _expected_faults():
        # An EngineError from one source drops only that source for this read.
        return False, None
    except Exception as error:
        # P's data must not fail Q's read: drop only this source, and report it.
        _diagnose(error)
        return False, None


def foreign_candidate_state(store, receiver_project_id, source, relay_id, seat_id, *, catalogue=None,
                            held_probes=None) -> str:
    """The doorbell's confirm_opened: "opened", "untaken" or "skip" (design erratum 7 r7 section 3).

    "opened" when the source shows the TO row opened, "untaken" when it would
    offer the row, "skip" when it drops the candidate itself. A source dropped
    for this read answers "untaken" (r4 section 2). Runs outside any writer job. Inside a read_catalogue callback,
    pass its connection as catalogue: the source-fault probe then reads it, and
    each probe that passes appends to held_probes, so that the caller can run
    the real catalogue probe after the callback returns.
    """
    from relay_engine import xproject
    from relay_engine.queries import confirm_foreign_offers

    def probe():
        with closing(catalogue.execute('SELECT 1 FROM xproject_inbox LIMIT 1')) as cursor:
            cursor.fetchall()
        if held_probes is not None:
            held_probes.append(source)

    key = (source, relay_id, seat_id)
    read, result = read_foreign_source(store, source, lambda conn: confirm_foreign_offers(
        conn, receiver_project_id, [key], release=xproject.release),
        probe=None if catalogue is None else probe)
    if not read or key in result.offers:
        return 'untaken'
    return 'opened' if key in result.opened else 'skip'


@dataclass(frozen=True)
class DeliveryPort:
    store: StorePort
    state: delivery_state.DeliveryState
    project_id: str
    clock: Callable[[], int]

    def take(self, binding, relay, holder, kind, connection):
        self.state.take(self.project_id, delivery_state.Claim(
            relay, binding.seat_id, binding.session_id, binding.generation,
            holder, kind, connection, self.clock(), None))

    def read_page(self, binding, holder, limit, after=None, *, with_interval=False):
        from relay_engine.api_settings import INTERVAL
        from relay_engine.queries import deliverable_page, foreign_settlement, project_settings

        def page(conn):
            # Currency, the page and the settled ids share a snapshot, even on unbound readers.
            own_snapshot = not conn.in_transaction
            if own_snapshot:
                conn.execute('BEGIN').close()
            try:
                current = delivery_binding(conn, binding)
                exclude = self.state.excluded(self.project_id, current.seat_id,
                                              current.session_id, current.generation, holder)
                result = deliverable_page(conn, current.seat_id, current.generation,
                                          limit, after_handle=after, exclude=exclude)
                settled, known = foreign_settlement(conn, current.seat_id, current.generation)
                interval = None
                if with_interval:
                    interval = project_settings(conn, self.project_id).values[INTERVAL] * 1000
                return result, current.seat_id, exclude, settled, known, interval
            finally:
                if own_snapshot and conn.in_transaction:
                    conn.execute('ROLLBACK').close()

        local, seat, exclude, settled, known, interval = self.store.read(self.project_id, page)
        rows, foreign_more, opened = self._foreign_part(
            seat, settled | frozenset(exclude), known, limit - len(local.rows))
        result = FeedPage(list(local.rows) + rows, local.more, local.newest_handle, local.held,
                          local.operator_pending, foreign_more, opened)
        return (result, interval) if with_interval else result

    def _foreign_part(self, seat, skip, known, room):
        """Offer confirmed foreign rows into the room the local page left (design r2 section 4)."""
        from relay_engine import xproject
        from relay_engine.queries import (FOREIGN_FEED_CONFIRMS, ForeignSourceOutage, confirm_foreign_offers,
                                          foreign_inbox_scan)

        room = min(max(room, 0), FOREIGN_FEED_CONFIRMS)
        try:
            scanned = self.store.read_catalogue(lambda conn: foreign_inbox_scan(
                conn, self.project_id, seat, skip=skip, want=room + 1))
        except _expected_faults():
            # A catalogue fault ends only the foreign part; a local wait never fails on it.
            return [], True, ()
        except Exception as error:
            _diagnose(error)
            return [], True, ()
        candidates = scanned[:room]
        foreign_more = len(scanned) > room
        groups = {}
        for source, relay_id in candidates:
            groups.setdefault(source, []).append((source, relay_id, seat))
        offered, opened = {}, []
        for source, keys in groups.items():
            def confirm(conn, keys=keys, source=source):
                with closing(conn.execute('SELECT name FROM projects WHERE id=?', (source,))) as cursor:
                    named = cursor.fetchone()
                return (None if named is None else named[0],
                        confirm_foreign_offers(conn, self.project_id, keys, release=xproject.release))

            try:
                read, answer = read_foreign_source(self.store, source, confirm)
            except ForeignSourceOutage:
                return [], True, ()
            if not read:
                foreign_more = True
                continue
            name, result = answer
            if name is None:
                foreign_more = True
                continue
            if result.dropped:
                foreign_more = True
            opened.extend((source, relay_id) for source, relay_id, _ in sorted(result.opened))
            for key, offer in result.offers.items():
                offered[key[1]] = ForeignRow(offer.relay_id, offer.sender_address, offer.subject,
                                             offer.relay_id in known, name)
        rows = [offered[relay_id] for _, relay_id in candidates if relay_id in offered]
        return rows, foreign_more, tuple(opened)

    def settle_opened(self, binding, opened):
        """Record source-opened rows in Q; the caller's answer does not depend on the result."""
        import sqlite3

        from relay_engine.api_sessions import BindingUnavailable
        from relay_engine.api_writer import NestedWriterJob, UndeclaredFile, WriterUnavailable
        from relay_engine.errors import EngineError
        from relay_engine.store_layout import LayoutFault

        if not opened:
            return
        try:
            self.store.submit(self.project_id, _ForeignOpenedJob(self, binding, tuple(opened)))
        except (DeliveryBindingRefused, BindingUnavailable, WriterUnavailable, NestedWriterJob,
                UndeclaredFile, LayoutFault, sqlite3.Error, OSError, EngineError):
            pass
        except Exception as error:
            # The answer never changes on the settle job's result.
            from relay_engine import strings

            try:
                strings.report_diagnostic(error)
            except Exception:
                pass


@dataclass(frozen=True)
class DeliveryService:
    store: StorePort
    clock: Callable[[], int]
    delivery_store_id: str | None

    def scoped(self, binding: SeatBinding) -> DeliveryPort | None:
        if self.delivery_store_id is None:
            return None
        state = delivery_state.state_for(self.delivery_store_id)
        if state is None:
            return None
        return DeliveryPort(self.store, state, binding.project_id, self.clock)


@dataclass(frozen=True)
class _AcknowledgementJob:
    port: DeliveryPort
    binding: SeatBinding
    relay_id: str

    @property
    def files(self) -> frozenset[str]:
        return frozenset({self.port.store.ledger_file(self.port.project_id)})

    def run(self, conn):
        from relay_engine.api_writer import JobOutcome
        from relay_engine.queries import mark_delivered_step

        current = delivery_binding(conn, self.binding)
        at_ms = self.port.clock()
        try:
            word = mark_delivered_step(conn, self.relay_id, current.seat_id,
                                       current.generation, at_ms)
        except ValueError:
            return JobOutcome(False, _NOT_A_RECIPIENT)
        return JobOutcome(True, (word, at_ms))


@dataclass(frozen=True)
class _ForeignOpenedJob:
    port: DeliveryPort
    binding: SeatBinding
    opened: tuple[tuple[str, str], ...]

    @property
    def files(self) -> frozenset[str]:
        return frozenset({self.port.store.ledger_file(self.port.project_id)})

    def run(self, conn):
        from relay_engine.api_writer import JobOutcome
        from relay_engine.queries import mark_foreign_opened_step

        current = delivery_binding(conn, self.binding)
        at_ms = self.port.clock()
        for source, relay_id in self.opened:
            mark_foreign_opened_step(conn, relay_id, source, current.seat_id, at_ms)
        return JobOutcome(True, None)


def _foreign_source(port, binding, relay_id):
    """Read the catalogue's TO row for this seat outside any writer job (erratum 7 r5)."""
    def read(conn):
        with closing(conn.execute(
                "SELECT source_project_id FROM xproject_inbox WHERE relay_id=? AND receiver_project_id=?"
                " AND seat_id=? AND role='to' ORDER BY inbox_seq LIMIT 1",
                (relay_id, port.project_id, binding.seat_id))) as cursor:
            row = cursor.fetchone()
        return None if row is None else row[0]

    return port.store.read_catalogue(read)


@dataclass(frozen=True)
class _ForeignAcknowledgementJob:
    port: DeliveryPort
    binding: SeatBinding
    relay_id: str
    holder: str
    source_project_id: str

    @property
    def files(self) -> frozenset[str]:
        return frozenset({self.port.store.ledger_file(self.port.project_id)})

    def run(self, conn):
        from relay_engine.api_writer import JobOutcome
        from relay_engine.queries import mark_foreign_delivered_step

        current = delivery_binding(conn, self.binding)
        try:
            self.port.state.require_holder(self.port.project_id, current.seat_id, self.relay_id,
                                           current.session_id, current.generation, self.holder)
        except delivery_state.ClaimNotHeld:
            return JobOutcome(False, _CLAIM_NOT_HELD)
        at_ms = self.port.clock()
        word = mark_foreign_delivered_step(conn, self.relay_id, self.source_project_id,
                                           current.seat_id, current.generation, at_ms)
        return JobOutcome(True, (word, at_ms))


def _foreign_acknowledgement(port, binding, relay_id, holder):
    """The foreign path: a catalogue read, then a Q-only job through the existing submit."""
    import sqlite3

    from relay_engine.api_writer import UndeclaredFile, WriterUnavailable
    from relay_engine.store_layout import LayoutFault

    try:
        source = _foreign_source(port, binding, relay_id)
    except (WriterUnavailable, LayoutFault, UndeclaredFile, sqlite3.Error):
        return _NOT_READY
    if source is None:
        return _NOT_A_RECIPIENT
    return port.store.submit(port.project_id,
                             _ForeignAcknowledgementJob(port, binding, relay_id, holder, source))


@dataclass(frozen=True)
class _DoorbellReportJob:
    port: DeliveryPort
    binding: SeatBinding
    state: str
    reason: str | None

    @property
    def files(self) -> frozenset[str]:
        return frozenset({self.port.store.ledger_file(self.port.project_id)})

    def run(self, conn):
        from relay_engine.api_writer import JobOutcome
        from relay_engine.queries import set_doorbell_state_step

        current = delivery_binding(conn, self.binding)
        at_ms = self.port.clock()
        try:
            set_doorbell_state_step(conn, current.session_id, self.state, self.reason, at_ms)
        except ValueError:
            raise DeliveryBindingRefused('session_not_current') from None
        version = self.port.state.next_version()
        return JobOutcome(True, (version, self.reason, at_ms))


def _job_refusal(outcome):
    if outcome.indeterminate:
        return _HANDLER_FAULT
    if isinstance(outcome.value, ComponentRefusal):
        return outcome.value
    if outcome.fault == 'stop_unwritten':
        return _NOT_READY
    if not outcome.commit or outcome.fault is not None:
        return _HANDLER_FAULT
    return None


def _acknowledge(port, args, binding, _connection):
    relay, holder = args['relay_id'], args['holder_id']
    try:
        port.state.require_holder(port.project_id, binding.seat_id, relay, binding.session_id,
                                  binding.generation, holder)
    except delivery_state.ClaimNotHeld:
        return _CLAIM_NOT_HELD
    outcome = port.store.submit(port.project_id, _AcknowledgementJob(port, binding, relay))
    refusal = _job_refusal(outcome)
    if refusal is _NOT_A_RECIPIENT:
        # The local job is unchanged; only its not_a_recipient reaches the catalogue.
        outcome = _foreign_acknowledgement(port, binding, relay, holder)
        refusal = outcome if isinstance(outcome, ComponentRefusal) else _job_refusal(outcome)
    if refusal is not None:
        return refusal
    word, at_ms = outcome.value
    port.state.mark_acknowledged(port.project_id, binding.seat_id, relay, holder, at_ms)
    return {'outcome': word}


def _doorbell_report(port, args, binding, _connection):
    from relay_engine.schema import DOORBELL_OFF_REASONS

    state, reason = args['state'], args.get('reason')
    if not ((state == 'armed' and reason in (None, 'backlog'))
            or (state == 'unavailable' and reason == 'monitor-tool')
            or (state == 'off' and reason in DOORBELL_OFF_REASONS)):
        return _INVALID_ARGS
    outcome = port.store.submit(port.project_id, _DoorbellReportJob(port, binding, state, reason))
    refusal = _job_refusal(outcome)
    if refusal is not None:
        return refusal
    version, reason, at_ms = outcome.value
    port.state.publish_report(port.project_id, binding.session_id, version, state,
                              reason, args['instance_id'], at_ms)
    return {'doorbell_at': str(at_ms)}


def _row(value):
    row = {'relay_id': value.relay_id, 'sender': value.sender_address,
           'subject': value.subject, 'reoffer': 'true' if value.reoffer else 'false'}
    if isinstance(value, ForeignRow):
        row['source_project'] = value.source_project
    return row


def _flag(value):
    return 'true' if value else 'false'


def _claim(port, args, binding, connection):
    if connection is None:
        return _NOT_READY
    port.take(binding, args['relay_id'], args['holder_id'], args['holder_kind'], connection)
    return {'claimed': 'true'}


def _list(port, args, binding, connection):
    claim = args['claim'] == 'true'
    holder, kind = args.get('holder_id'), args.get('holder_kind')
    if claim and (holder is None or kind is None):
        return _INVALID_ARGS
    if claim and connection is None:
        return _NOT_READY
    page = port.read_page(binding, holder, int(args.get('limit', '20')))
    rows = []
    for value in page.rows:
        if claim:
            try:
                port.take(binding, value.relay_id, holder, kind, connection)
            except delivery_state.ClaimHeld:
                continue
        rows.append(_row(value))
    # The settle job runs after the page read and outside the delivery condition.
    port.settle_opened(binding, page.opened)
    return {'rows': rows, 'more': str(page.more), 'foreign_more': _flag(page.foreign_more)}


def _wait(port, args, binding, _connection):
    received = port.clock()
    deadline = monotonic() + int(args['timeout_ms']) / 1000
    instance = args['instance_id']
    limit = int(args.get('limit', '20'))
    after = int(args['after_handle']) if 'after_handle' in args else None
    condition = port.state.condition(port.project_id)
    first = True
    exempt = False
    opened = {}
    # Read while holding the condition so an admission cannot slip between an
    # empty read and parking. Producers notify after committing and dropping
    # their store lock.
    with condition:
        while True:
            page, interval = port.read_page(binding, instance, limit, after, with_interval=True)
            opened.update(dict.fromkeys(page.opened))
            if first:
                port.state.beat(port.project_id, binding.session_id, instance, received)
                exempt = port.state.take_first_wait(port.project_id, binding.session_id, instance)
                first = False
            hold_ms = 0
            if page.rows and not exempt and not page.operator_pending:
                hold_ms = port.state.in_interval(port.project_id, binding.session_id, interval)
            remaining = deadline - monotonic()
            if hold_ms:
                if remaining <= 0:
                    result = {'rows': [], 'more': '0', 'newest_handle': args.get('after_handle'),
                              'held': None if page.held is None else str(page.held),
                              'foreign_more': _flag(page.foreign_more)}
                    break
                condition.wait(min(remaining, hold_ms / 1000))
                continue
            if page.rows or remaining <= 0:
                if page.rows:
                    port.state.rang(port.project_id, binding.session_id, more=page.more > 0,
                                    instance_id=instance)
                result = {'rows': [_row(value) for value in page.rows], 'more': str(page.more),
                          'newest_handle': None if page.newest_handle is None else str(page.newest_handle),
                          'held': None if page.held is None else str(page.held),
                          'foreign_more': _flag(page.foreign_more)}
                break
            condition.wait(remaining)
    # The settle job runs after the condition's block exits, and the answer waits for it.
    port.settle_opened(binding, tuple(opened))
    return result


def _handle(operation, args, binding, platform, connection):
    import sqlite3

    from relay_engine.api_sessions import BindingUnavailable
    from relay_engine.api_writer import WriterUnavailable

    try:
        port = platform.delivery.scoped(binding)
        if port is None:
            return _NOT_READY
        return operation(port, args, binding, connection)
    except DeliveryBindingRefused as refusal:
        return ComponentRefusal('E_API_AUTH', str(refusal))
    except delivery_state.ClaimHeld:
        return ComponentRefusal('E_API_CONFLICT', 'claim_held')
    except (BindingUnavailable, WriterUnavailable, sqlite3.Error):
        return _NOT_READY


def _handle_claim(args, binding, port, *, connection_id):
    return _handle(_claim, args, binding, port, connection_id)


def _handle_list(args, binding, port, *, connection_id):
    return _handle(_list, args, binding, port, connection_id)


def _handle_wait(args, binding, port, *, connection_id):
    return _handle(_wait, args, binding, port, connection_id)


def _handle_acknowledge(args, binding, port):
    return _handle(_acknowledge, args, binding, port, None)


def _handle_doorbell_report(args, binding, port):
    return _handle(_doorbell_report, args, binding, port, None)


def _handle_session_is_open(args, _principal, platform):
    import sqlite3

    from relay_engine import store_layout, store_steps
    from relay_engine.api_writer import UndeclaredFile, WriterUnavailable
    from relay_engine.errors import EngineError

    try:
        project = store_layout._canonical_id(args['project_id'])
    except ValueError:
        return {'state': 'unknown-session'}

    def read(connections):
        with closing(connections[project].execute(
                'SELECT ended_at, generation FROM seat_sessions WHERE id=?',
                (args['session_id'],))) as cursor:
            row = cursor.fetchone()
        if row is None:
            return 'unknown-session'
        ended_at, generation = row
        return 'open' if ended_at is None and str(generation) == args['generation'] else 'closed'

    store = platform.delivery.store
    try:
        if store.read_catalogue(lambda conn: store_layout.route_state(conn, project)) != 'active':
            return {'state': 'unknown-session'}
        return {'state': store.read_declared(store_steps.Declared(None, {project: 'read'}), read)}
    except (UndeclaredFile, WriterUnavailable, store_layout.LayoutFault, sqlite3.Error):
        return _NOT_READY
    except EngineError as refusal:
        if refusal.code == 'E-SCHEMA-MISMATCH':
            return _NOT_READY
        raise


@dataclass(frozen=True)
class SessionState:
    session_id: str
    project_id: str
    seat_id: str
    generation: int
    seat_address: str | None
    host_kind: str
    state: str | None
    reason: str | None
    state_at_ms: int | None


def open_session_states(port: StorePort, project_ids: Sequence[str]) -> tuple[SessionState, ...]:
    """Read the open sessions Console can observe in the given projects."""
    import sqlite3

    from relay_engine import addresses, store_layout
    from relay_engine.api_writer import UndeclaredFile, WriterUnavailable
    from relay_engine.errors import EngineError

    if not project_ids:
        return ()
    try:
        memory = delivery_state.state_for(port.store_id())
    except (WriterUnavailable, store_layout.LayoutFault, UndeclaredFile, sqlite3.Error):
        return ()
    except EngineError as refusal:
        if refusal.code != 'E-SCHEMA-MISMATCH':
            raise
        return ()
    # Beats and reports use the same injected clock as DeliveryState.
    now = memory._clock() if memory is not None else 0

    def read(conn):
        with closing(conn.execute(
            "SELECT ss.id, ss.seat_id, ss.generation, t.name, s.role, ss.host,"
            " ss.doorbell_state, ss.doorbell_reason, ss.doorbell_at"
            " FROM seat_sessions ss"
            " LEFT JOIN seats s ON s.id=ss.seat_id"
            " LEFT JOIN team_instances t ON t.id=s.team_instance_id AND t.closed_at IS NULL"
            " WHERE ss.ended_at IS NULL"
        )) as cursor:
            return cursor.fetchall()

    sessions = []
    for project in project_ids:
        try:
            rows = port.read(project, read)
        except (WriterUnavailable, store_layout.LayoutFault, UndeclaredFile, sqlite3.Error):
            continue
        except EngineError as refusal:
            if refusal.code != 'E-SCHEMA-MISMATCH':
                raise
            continue
        for session, seat, generation, team, role, host, state, reason, at_ms in rows:
            address = addresses.render(addresses.Address(team=team, role=role)) if team is not None else None
            heard = (delivery_state.Heard(None, None, None, None) if memory is None
                     else memory.heard(project, session))
            report = delivery_state.heard_state(state, reason, at_ms, heard, now)
            sessions.append(SessionState(session, project, seat, generation, address, host, *report))
    return tuple(sessions)


def delivery_handlers():
    return {'delivery.acknowledge': _handle_acknowledge, 'delivery.claim': _handle_claim,
            'delivery.list': _handle_list, 'delivery.wait': _handle_wait,
            'session.doorbell-state': _handle_doorbell_report,
            'session.is-open': _handle_session_is_open}
