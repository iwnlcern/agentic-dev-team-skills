"""The ledger writer owns the authorization, files and rows for a seat key."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from enum import Enum
import sqlite3
from typing import TYPE_CHECKING
from uuid import UUID

from relay_engine import addresses, api_keys, api_sessions, errors, identity_import
from relay_engine import lifecycle_outbox, provisioning_files as files, store_layout, store_steps
from relay_engine.api_protocol import ComponentRefusal, SeatBinding
from relay_engine.api_writer import DeclaredJob, JobOutcome, UndeclaredFile, WriterUnavailable
from relay_engine.submit import new_uuid7

if TYPE_CHECKING:
    from relay_engine.api_submit import ServiceContext


class Act(Enum):
    CLAIM = 'claim'
    ISSUE = 'issue'
    REPLACE = 'replace'
    REPLACE_TOP = 'replace_top'


@dataclass(frozen=True)
class ProvisionRequest:
    target: addresses.Address
    key_id: str
    skill: str
    boot_relay_id: str


@dataclass(frozen=True)
class ProvisionResult:
    seat_address: str
    key_path: str
    boot_path: str | None = None
    ended_key_id: str | None = None


def _auth(cause):
    return ComponentRefusal('E_API_AUTH', cause)


def _conflict(cause):
    return ComponentRefusal('E_API_CONFLICT', cause)


def _lookup(cause):
    return ComponentRefusal('E_API_NOT_FOUND', cause)


_INVALID = ComponentRefusal('E_API_PROTOCOL', 'invalid_args')
_NOT_READY = ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
_FAULT = ComponentRefusal('E_API_INTERNAL', 'handler_fault')


def _one(conn, sql, parameters):
    with closing(conn.execute(sql, parameters)) as cursor:
        return cursor.fetchone()


def boot_relay_addressed_to(conn, relay_id: str, seat_id: str) -> bool:
    return _one(conn, "SELECT 1 FROM recipients r JOIN relays b ON b.id=r.relay_id"
                " WHERE r.relay_id=? AND r.seat_id=? AND r.role='to'",
                (relay_id, seat_id)) is not None


@dataclass(frozen=True)
class _Seat:
    project_id: str
    project: str
    team: str
    team_id: str
    level: str
    closed_at: int | None
    seat_id: str
    role: str
    state: str

    def address(self):
        return addresses.render(addresses.Address(self.team, self.role, self.project))


def _target(conn, target):
    row = _one(conn, 'SELECT p.id,p.name,t.name,t.id,t.level,t.closed_at,s.id,s.role,s.state'
               ' FROM seats s JOIN team_instances t ON s.team_instance_id=t.id'
               ' JOIN projects p ON p.id=t.project_id'
               ' WHERE t.name=? AND s.role=? AND (? IS NULL OR p.name=?)'
               ' ORDER BY t.closed_at IS NOT NULL,t.opened_at DESC LIMIT 1',
               (target.team, target.role, target.project, target.project))
    return None if row is None else _Seat(*row)


def _issue_target(conn, request, binding):
    try:
        api_sessions.require_current_binding(conn, binding)
    except errors.EngineError as error:
        if error.code == 'E-SENDER-NOT-CURRENT':
            return _auth(error.params['reason'])
        raise
    seat = _target(conn, request.target)
    if seat is None:
        return _lookup('seat_unknown')
    top = identity_import.TOP_SEAT_ROLES.get(seat.level)
    caller = _one(conn, 'SELECT role FROM seats WHERE id=?', (binding.seat_id,))
    if (seat.closed_at is not None or seat.team_id != binding.team_instance_id
            or seat.seat_id == binding.seat_id or caller is None or caller[0] != top):
        return _auth('not_top_seat')
    if seat.state == 'stood-down':
        return _auth('seat_stood_down')
    if not boot_relay_addressed_to(conn, request.boot_relay_id, seat.seat_id):
        return _conflict('boot_relay_invalid')
    return seat


def _check_boot(path, expected):
    try:
        existing = files.read_boot_file(path, expected)
        if existing is None and not files.publish_file(path, expected):
            existing = files.read_boot_file(path, expected)
        return existing is None or existing == expected
    except files.KeyFileInvalid:
        return False


@dataclass(frozen=True)
class ProvisionJob:
    files: frozenset[str]
    act: Act
    request: ProvisionRequest
    binding: SeatBinding
    store_root: str
    now_ms: int

    def run(self, conn) -> JobOutcome:
        seat = _issue_target(conn, self.request, self.binding)
        if isinstance(seat, ComponentRefusal):
            return JobOutcome(False, seat)
        key_id = self.request.key_id
        key_path = str(store_layout.key_path(self.store_root, seat.project_id, seat.seat_id, key_id))
        boot_path = str(store_layout.boot_path(self.store_root, seat.project_id, seat.seat_id, key_id))
        result = ProvisionResult(seat.address(), key_path, boot_path)
        boot = files.boot_bytes(self.request.skill, result.seat_address, key_path,
                               self.request.boot_relay_id)
        key_row = _one(conn, 'SELECT seat_id,key_verifier,ended_at FROM seat_occupants WHERE key_id=?',
                       (key_id,))
        if key_row is not None:
            if key_row[0] != seat.seat_id:
                return JobOutcome(False, _conflict('key_file_invalid'))
            if key_row[2] is not None:
                return JobOutcome(False, _conflict('key_superseded'))
            try:
                secret = files.read_key_secret(key_path, key_id)
                if secret is None or not api_keys.verifier_matches(key_row[1], key_id, secret):
                    return JobOutcome(False, _conflict('key_material_lost'))
            except files.KeyFileInvalid:
                return JobOutcome(False, _conflict('key_material_lost'))
            if not _check_boot(boot_path, boot):
                return JobOutcome(False, _conflict('boot_file_mismatch'))
            return JobOutcome(False, result)

        if seat.state != 'vacant' or _one(conn,
                'SELECT id FROM seat_occupants WHERE seat_id=? AND ended_at IS NULL',
                (seat.seat_id,)) is not None:
            return JobOutcome(False, _conflict('seat_occupied'))
        try:
            files.seat_folder(self.store_root, seat.project_id, seat.seat_id)
            secret = files.read_key_secret(key_path, key_id)
            if secret is None:
                secret = api_keys.new_key_secret()
                key = f'{api_keys.KEY_FORMAT} {key_id} {secret}\n'.encode('ascii')
                if not files.publish_file(key_path, key):
                    secret = files.read_key_secret(key_path, key_id)
                    if secret is None:
                        return JobOutcome(False, _conflict('key_file_invalid'))
        except files.KeyFileInvalid:
            return JobOutcome(False, _conflict('key_file_invalid'))
        if not _check_boot(boot_path, boot):
            return JobOutcome(False, _conflict('boot_file_mismatch'))

        occupant = new_uuid7(self.now_ms)
        conn.execute('INSERT INTO seat_occupants(id,seat_id,key_id,key_verifier,issued_at)'
                     ' VALUES (?,?,?,?,?)', (occupant, seat.seat_id, key_id,
                     api_keys.key_verifier(key_id, secret), self.now_ms)).close()
        conn.execute("UPDATE seats SET state='occupied' WHERE id=?", (seat.seat_id,)).close()
        lifecycle_outbox.append_seat_row(conn, project_id=seat.project_id, subkind='seat_registered',
            seat_id=seat.seat_id, old_occupant_id=None, new_occupant_id=occupant,
            actor_kind='occupant', actor_occupant_id=self.binding.occupant_id,
            committed_at_ms=self.now_ms)
        return JobOutcome(True, result)


class ProvisioningService:
    def __init__(self, context: ServiceContext):
        self.context = context

    def _reserve(self, project_id, key_id, now_ms):
        def write(conns):
            catalogue = conns['catalogue']
            found = store_layout.route_key(catalogue, key_id)
            if found is None:
                store_layout.add_key_route(catalogue, key_id, project_id, now_ms)
                return JobOutcome(True, None)
            return JobOutcome(False, None if found == project_id else _conflict('key_file_invalid'))
        result = self.context.port.submit_declared(DeclaredJob(store_steps.Declared('written', {}), write))
        return _FAULT if result.indeterminate or result.fault is not None else result.value

    def issue(self, args: Mapping, binding: SeatBinding) -> Mapping | ComponentRefusal:
        try:
            target = addresses.parse_address(args['seat_address'])
            key_id = args['key_id']
            parsed = UUID(key_id)
            if parsed.version != 7 or str(parsed) != key_id or target.special is not None:
                return _INVALID
        except ValueError:
            return _INVALID
        project = binding.project_id
        port = self.context.port
        try:
            with closing(store_layout.open_catalogue_readonly(self.context.store_root)) as catalogue:
                try:
                    store_layout.route(catalogue, project_id=project)
                except store_layout.RouteUnavailable as error:
                    return _lookup('project_unknown') if error.cause == 'not-found' else _NOT_READY
        except (store_layout.LayoutFault, OSError, sqlite3.Error):
            return _NOT_READY
        try:
            if project not in port.served_projects():
                return _NOT_READY
            request = ProvisionRequest(target, key_id, args['skill'], args['boot_relay_id'])
            now = self.context.clock()
            refusal = self._reserve(project, key_id, now)
            if refusal is not None:
                return refusal
            outcome = port.submit(project, ProvisionJob(frozenset({port.ledger_file(project)}),
                Act.ISSUE, request, binding, str(store_layout.resolve_root(self.context.store_root)), now))
        except (UndeclaredFile, WriterUnavailable):
            return _NOT_READY
        if outcome.indeterminate or outcome.fault is not None:
            return _FAULT
        if isinstance(outcome.value, ProvisionResult):
            result = outcome.value
            return {'seat_address': result.seat_address, 'key_path': result.key_path,
                    'boot_path': result.boot_path}
        return outcome.value
