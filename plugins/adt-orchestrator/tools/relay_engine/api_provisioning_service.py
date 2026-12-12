"""The ledger writer owns the authorization, files and rows for a seat key."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from enum import Enum
import os
import sqlite3
from threading import Lock
from typing import TYPE_CHECKING
from uuid import UUID

from relay_engine import addresses, api_keys, api_sessions, approval_seal, approvals, errors, identity_import
from relay_engine import lifecycle_outbox, provisioning_files as files, store_layout, store_steps, strings
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.api_protocol import ComponentRefusal, SeatBinding
from relay_engine.api_submit import map_refusal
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
    skill: str | None = None
    boot_relay_id: str | None = None


@dataclass(frozen=True)
class ProvisionResult:
    seat_address: str
    key_path: str
    boot_path: str | None = None
    ended_key_id: str | None = None
    seat_id: str | None = None


def _auth(cause):
    return ComponentRefusal('E_API_AUTH', cause)


def _conflict(cause):
    return ComponentRefusal('E_API_CONFLICT', cause)


def _lookup(cause):
    return ComponentRefusal('E_API_NOT_FOUND', cause)


_INVALID = ComponentRefusal('E_API_PROTOCOL', 'invalid_args')
_NOT_READY = ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
_FAULT = ComponentRefusal('E_API_INTERNAL', 'handler_fault')
_SEAL_UNUSABLE = ComponentRefusal('E_API_UNAVAILABLE', 'seal_unusable')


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
    fresh: bool = False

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


def _operator_target(conn, request):
    seat = _target(conn, request.target)
    if seat is None:
        return _lookup('seat_unknown')
    if seat.closed_at is not None or seat.state == 'stood-down':
        return _auth('seat_stood_down')
    if seat.role != identity_import.TOP_SEAT_ROLES.get(seat.level):
        return _auth('not_top_seat')
    return seat


@dataclass(frozen=True)
class TopSeatState:
    occupant_id: str | None
    issued_at: int = 0
    open_session: bool = False
    signed_in: bool = False


@dataclass(frozen=True)
class OccupantRow:
    seat_id: str
    verifier: str
    ended_at: int | None


class ClaimDecision(Enum):
    ISSUE = 'issue'
    DONE = 'done'
    REPLACE = 'replace'
    IN_USE = 'seat_in_use'
    RECENT = 'seat_claimed'


def claim_rule(top_seat: TopSeatState, k_row: OccupantRow | None, now_ms: int) -> ClaimDecision:
    if k_row is not None:
        return ClaimDecision.DONE
    if top_seat.occupant_id is None:
        return ClaimDecision.ISSUE
    if top_seat.open_session:
        return ClaimDecision.IN_USE
    if not top_seat.signed_in and now_ms - top_seat.issued_at < 600_000:
        return ClaimDecision.RECENT
    return ClaimDecision.REPLACE


@dataclass(frozen=True)
class ClaimRequest:
    project: str
    team: str
    role: str
    key_id: str
    parent: str | None


_SECOND_SEAT_ROLES = {
    'master': 'master-reviewer',
    'domain': 'domain-reviewer',
    'orchestrator': 'orchestrator-reviewer',
    'pair': 'implementer',
}


def open_team_step(conn, *, project_id: str, team: str, level: str,
                   parent_id: str | None, now_ms: int) -> str:
    """Open a team in the caller's ledger transaction, without committing."""
    team_id, top_id, second_id = (new_uuid7(now_ms) for _ in range(3))
    conn.execute('INSERT INTO team_instances(id,project_id,name,level,parent_instance_id,'
                 " opened_at,opened_by) VALUES (?,?,?,?,?,?,'claim')",
                 (team_id, project_id, team, level, parent_id, now_ms)).close()
    conn.executemany("INSERT INTO seats(id,team_instance_id,role,state) VALUES (?,?,?,'vacant')",
                     ((top_id, team_id, identity_import.TOP_SEAT_ROLES[level]),
                      (second_id, team_id, _SECOND_SEAT_ROLES[level]))).close()
    conn.execute('UPDATE projects SET top_seat_id=? WHERE id=? AND top_seat_id IS NULL',
                 (top_id, project_id)).close()
    return top_id


def _claim_parent(conn, project, parent):
    return _one(conn, 'SELECT id FROM team_instances'
                ' WHERE project_id=? AND name=? AND closed_at IS NULL', (project, parent))


def _open_claim_team(conn, request, now_ms):
    project = _one(conn, 'SELECT id FROM projects WHERE name=?', (request.project,))
    if project is None:
        return _lookup('project_unknown')
    project_id = project[0]
    level = next((level for level, role in identity_import.TOP_SEAT_ROLES.items()
                  if role == request.role), None)
    if level is None:
        return _INVALID
    parent_id = None
    if request.parent is not None:
        parent = _claim_parent(conn, project_id, request.parent)
        if parent is None:
            return _lookup('seat_unknown')
        parent_id = parent[0]
    top = open_team_step(conn, project_id=project_id, team=request.team, level=level,
                         parent_id=parent_id, now_ms=now_ms)
    (team_id,) = _one(conn, 'SELECT team_instance_id FROM seats WHERE id=?', (top,))
    return _Seat(project_id, request.project, request.team, team_id, level,
                 None, top, request.role, 'vacant', fresh=True)


def _claim_target(conn, request, now_ms):
    levels = identity_import.TOP_SEAT_ROLES
    row = _one(conn, 'SELECT p.id,p.name,t.name,t.id,t.level,t.closed_at'
               ' FROM team_instances t JOIN projects p ON p.id=t.project_id'
               ' WHERE p.name=? AND t.name=?'
               ' ORDER BY t.closed_at IS NOT NULL,t.opened_at DESC LIMIT 1',
               (request.project, request.team))
    if row is None:
        return _open_claim_team(conn, request, now_ms)
    role = levels.get(row[4])
    if role != request.role:
        return _conflict('top_role_mismatch')
    if row[5] is not None:
        return _auth('seat_stood_down')
    if request.parent is not None and _claim_parent(conn, row[0], request.parent) is None:
        return _lookup('seat_unknown')
    seat = _one(conn, 'SELECT id,role,state FROM seats WHERE team_instance_id=? AND role=?',
                (row[3], role))
    if seat is None:
        return _lookup('seat_unknown')
    if seat[2] == 'stood-down':
        return _auth('seat_stood_down')
    return _Seat(*row, *seat)


def _key_for_publication(root, seat, key_id, key_path):
    files.seat_folder(root, seat.project_id, seat.seat_id)
    secret = files.read_key_secret(key_path, key_id)
    if secret is None:
        secret = api_keys.new_key_secret()
        key = f'{api_keys.KEY_FORMAT} {key_id} {secret}\n'.encode('ascii')
        if not files.publish_file(key_path, key):
            secret = files.read_key_secret(key_path, key_id)
            if secret is None:
                raise files.KeyFileInvalid()
    return secret


class _ClaimPublication:
    """Hand a newly opened seat's private folder to known-rollback cleanup."""

    def __init__(self):
        self._lock = Lock()
        self._discarded = False
        self._folder = None

    def publish(self, root, seat, key_id, key_path):
        folder = (root, seat.project_id, seat.seat_id, key_id, os.path.dirname(key_path))
        try:
            return _key_for_publication(root, seat, key_id, key_path)
        finally:
            with self._lock:
                discarded = self._discarded
                if not discarded:
                    self._folder = folder
            # A stop can tell the caller that no commit is possible before this
            # writer finishes publishing. The last side to arrive owns cleanup.
            if discarded:
                self._remove(folder)

    def discard(self):
        with self._lock:
            self._discarded = True
            folder, self._folder = self._folder, None
        if folder is not None:
            self._remove(folder)

    @staticmethod
    def _remove(folder):
        root, project_id, seat_id, key_id, directory = folder
        try:
            files.delete_occupant_files(root, project_id, seat_id, key_id)
            os.rmdir(directory)
        except OSError:
            # Do not expose filesystem paths or remove any other entry.
            pass


def _end_occupant(conn, occupant, now_ms):
    conn.execute('UPDATE seat_sessions SET ended_at=? WHERE occupant_id=? AND ended_at IS NULL',
                 (now_ms, occupant)).close()
    conn.execute('UPDATE seat_occupants SET ended_at=? WHERE id=?', (now_ms, occupant)).close()


def _claim(conn, request, root, now_ms, publication=None):
    seat = _claim_target(conn, request, now_ms)
    if isinstance(seat, ComponentRefusal):
        return JobOutcome(False, seat)
    key_id = request.key_id
    key_path = str(store_layout.key_path(root, seat.project_id, seat.seat_id, key_id))
    key_record = _one(conn, 'SELECT seat_id,key_verifier,ended_at FROM seat_occupants WHERE key_id=?',
                      (key_id,))
    key_row = None if key_record is None else OccupantRow(*key_record)
    result = ProvisionResult(seat.address(), key_path)
    old = None
    if key_row is None:
        old = _one(conn, 'SELECT o.id,o.key_id,o.issued_at,'
                   ' EXISTS(SELECT 1 FROM seat_sessions WHERE occupant_id=o.id AND ended_at IS NULL),'
                   ' EXISTS(SELECT 1 FROM seat_sessions WHERE occupant_id=o.id)'
                   ' FROM seat_occupants o WHERE o.seat_id=? AND o.ended_at IS NULL', (seat.seat_id,))
    state = TopSeatState(None) if old is None else TopSeatState(old[0], old[2], old[3], old[4])
    decision = claim_rule(state, key_row, now_ms)
    if decision is ClaimDecision.DONE:
        if key_row.seat_id != seat.seat_id:
            return JobOutcome(False, _conflict('key_file_invalid'))
        if key_row.ended_at is not None:
            return JobOutcome(False, _conflict('key_superseded'))
        try:
            secret = files.read_key_secret(key_path, key_id)
        except files.KeyFileInvalid:
            secret = None
        if secret is None or not api_keys.verifier_matches(key_row.verifier, key_id, secret):
            return JobOutcome(False, _conflict('key_material_lost'))
        return JobOutcome(False, result)

    if decision in (ClaimDecision.IN_USE, ClaimDecision.RECENT):
        return JobOutcome(False, _conflict(decision.value))
    publish = publication.publish if seat.fresh and publication is not None else _key_for_publication
    try:
        secret = publish(root, seat, key_id, key_path)
    except files.KeyFileInvalid:
        return JobOutcome(False, _conflict('key_file_invalid'))
    if decision is ClaimDecision.REPLACE:
        _end_occupant(conn, old[0], now_ms)
        result = ProvisionResult(seat.address(), key_path, ended_key_id=old[1], seat_id=seat.seat_id)
    occupant = new_uuid7(now_ms)
    conn.execute('INSERT INTO seat_occupants(id,seat_id,key_id,key_verifier,issued_at)'
                 ' VALUES (?,?,?,?,?)',
                 (occupant, seat.seat_id, key_id, api_keys.key_verifier(key_id, secret), now_ms)).close()
    conn.execute("UPDATE seats SET state='occupied' WHERE id=?", (seat.seat_id,)).close()
    lifecycle_outbox.append_seat_row(conn, project_id=seat.project_id,
        subkind='seat_registered' if old is None else 'seat_replaced',
        seat_id=seat.seat_id, old_occupant_id=state.occupant_id, new_occupant_id=occupant,
        actor_kind='occupant', actor_occupant_id=occupant, committed_at_ms=now_ms)
    return JobOutcome(True, result)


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
    request: ProvisionRequest | ClaimRequest
    binding: SeatBinding | None
    store_root: str
    now_ms: int
    publication: _ClaimPublication | None = None

    def run(self, conn) -> JobOutcome:
        if self.act is Act.CLAIM:
            try:
                return _claim(conn, self.request, self.store_root, self.now_ms, self.publication)
            except BaseException:
                # The claim body has no commit path. A raise from submit itself
                # is different: a caller interrupted while waiting gets no receipt.
                if self.publication is not None:
                    self.publication.discard()
                raise
        operator = self.act is Act.REPLACE_TOP
        seat = (_operator_target(conn, self.request) if operator
                else _issue_target(conn, self.request, self.binding))
        if isinstance(seat, ComponentRefusal):
            return JobOutcome(False, seat)
        key_id = self.request.key_id
        key_path = str(store_layout.key_path(self.store_root, seat.project_id, seat.seat_id, key_id))
        boot_path = None if operator else str(
            store_layout.boot_path(self.store_root, seat.project_id, seat.seat_id, key_id))
        result = ProvisionResult(seat.address(), key_path, boot_path)
        boot = None if operator else files.boot_bytes(
            self.request.skill, result.seat_address, key_path, self.request.boot_relay_id)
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
            if boot is not None and not _check_boot(boot_path, boot):
                return JobOutcome(False, _conflict('boot_file_mismatch'))
            return JobOutcome(False, result)

        old = _one(conn, 'SELECT id,key_id FROM seat_occupants WHERE seat_id=? AND ended_at IS NULL',
                   (seat.seat_id,))
        replacing = self.act in (Act.REPLACE, Act.REPLACE_TOP)
        if replacing:
            if seat.state != 'occupied' or old is None:
                return JobOutcome(False, _conflict('seat_vacant'))
        elif seat.state != 'vacant' or old is not None:
            return JobOutcome(False, _conflict('seat_occupied'))
        try:
            secret = _key_for_publication(self.store_root, seat, key_id, key_path)
        except files.KeyFileInvalid:
            return JobOutcome(False, _conflict('key_file_invalid'))
        if boot is not None and not _check_boot(boot_path, boot):
            return JobOutcome(False, _conflict('boot_file_mismatch'))

        if replacing:
            _end_occupant(conn, old[0], self.now_ms)
            result = ProvisionResult(seat.address(), key_path, boot_path, old[1], seat.seat_id)
        occupant = new_uuid7(self.now_ms)
        conn.execute('INSERT INTO seat_occupants(id,seat_id,key_id,key_verifier,issued_at)'
                     ' VALUES (?,?,?,?,?)', (occupant, seat.seat_id, key_id,
                     api_keys.key_verifier(key_id, secret), self.now_ms)).close()
        conn.execute("UPDATE seats SET state='occupied' WHERE id=?", (seat.seat_id,)).close()
        lifecycle_outbox.append_seat_row(conn, project_id=seat.project_id,
            subkind='seat_replaced' if replacing else 'seat_registered',
            seat_id=seat.seat_id, old_occupant_id=old[0] if replacing else None,
            new_occupant_id=occupant, actor_kind='operator' if operator else 'occupant',
            actor_occupant_id=None if operator else self.binding.occupant_id,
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
        return self._provision(args, Act.ISSUE, binding)

    def replace(self, args: Mapping, binding: SeatBinding) -> Mapping | ComponentRefusal:
        return self._provision(args, Act.REPLACE, binding)

    def replace_top(self, args: Mapping, principal: OperatorPrincipal) -> Mapping | ComponentRefusal:
        if not isinstance(principal, OperatorPrincipal) or principal.surface != 'terminal':
            return _auth('not_signed_in')
        if (set(args) != {'seat_address', 'key_id'}
                or not all(isinstance(value, str) for value in args.values())):
            return _INVALID
        return self._provision(args, Act.REPLACE_TOP, None)

    def _provision(self, args, act, binding):
        try:
            target = addresses.parse_address(args['seat_address'])
            key_id = args['key_id']
            parsed = UUID(key_id)
            if parsed.version != 7 or str(parsed) != key_id or target.special is not None:
                return _INVALID
        except ValueError:
            return _INVALID
        if binding is None and target.project is None:
            return _lookup('project_unknown')
        port = self.context.port
        root = str(store_layout.resolve_root(self.context.store_root))
        try:
            with closing(store_layout.open_catalogue_readonly(root)) as catalogue:
                try:
                    selector = {'name': target.project} if binding is None else {'project_id': binding.project_id}
                    project = store_layout.route(catalogue, **selector).project_id
                except store_layout.RouteUnavailable as error:
                    return _lookup('project_unknown') if error.cause == 'not-found' else _NOT_READY
        except (store_layout.LayoutFault, OSError, sqlite3.Error):
            return _NOT_READY
        try:
            if project not in port.served_projects():
                return _NOT_READY
            request = ProvisionRequest(target, key_id, args.get('skill'), args.get('boot_relay_id'))
            now = self.context.clock()
            refusal = self._reserve(project, key_id, now)
            if refusal is not None:
                return refusal
            outcome = port.submit(project, ProvisionJob(frozenset({port.ledger_file(project)}),
                act, request, binding, root, now))
        except (UndeclaredFile, WriterUnavailable):
            return _NOT_READY
        if outcome.indeterminate or outcome.fault is not None:
            return _FAULT
        return _public_result(outcome.value, root, project)

    def claim(self, args: Mapping) -> Mapping | ComponentRefusal:
        key_id = args['key_id']
        try:
            parsed = UUID(key_id)
            if parsed.version != 7 or str(parsed) != key_id:
                return _INVALID
            addresses.validate_name('project', args['project'])
            addresses.validate_name('team', args['team'])
            if 'parent' in args:
                addresses.validate_name('team', args['parent'])
        except ValueError:
            return _INVALID
        port = self.context.port
        root = str(store_layout.resolve_root(self.context.store_root))
        try:
            with closing(store_layout.open_catalogue_readonly(root)) as catalogue:
                route = _one(catalogue, 'SELECT project_id,state,held_by_job FROM project_routes WHERE name=?',
                             (args['project'],))
            now = self.context.clock()
            if route is None or route[1] == 'creating':
                if route is not None and route[2] is not None:
                    return _conflict('project_held')
                if 'parent' in args:
                    return _lookup('seat_unknown')
                try:
                    creation = port.request_project_create(args['project'], now)
                except (approvals.RecordsFault, approval_seal.SealUnusable) as error:
                    return _creation_fault(error, root, args['project'])
                if creation.answer == 'project_held':
                    return _conflict('project_held')
                if creation.answer in ('refused', 'indeterminate'):
                    return _FAULT
                if creation.answer != 'served' or creation.project_id is None:
                    return _NOT_READY
                project = creation.project_id
            else:
                project = route[0]
                if project not in port.served_projects():
                    return _NOT_READY
            refusal = self._reserve(project, key_id, now)
            if refusal is not None:
                return refusal
            request = ClaimRequest(args['project'], args['team'], args['role'], key_id, args.get('parent'))
            publication = _ClaimPublication()
            outcome = port.submit(project, ProvisionJob(frozenset({port.ledger_file(project)}),
                                        Act.CLAIM, request, None, root, now, publication))
            if not outcome.commit and not outcome.indeterminate:
                publication.discard()
        except (store_layout.LayoutFault, OSError, sqlite3.Error, UndeclaredFile, WriterUnavailable):
            return _NOT_READY
        if outcome.indeterminate or outcome.fault is not None:
            return _FAULT
        return _public_result(outcome.value, root, project)


def _creation_fault(error, root, name):
    """Answer a records or seal fault from creation by the state it left (create-route note r9)."""
    try:
        with closing(store_layout.open_catalogue_readonly(root)) as catalogue:
            route = _one(catalogue, 'SELECT project_id,state,held_by_job FROM project_routes WHERE name=?',
                         (name,))
        if route is None or route[1] != 'creating' or route[2] is not None:
            return _FAULT
        project = route[0]
        # ensure_first_pointer's pre-image: none when the project's seal folder is absent.
        folder = approval_seal.folder_state(project)
        if folder == 'unreadable':
            return _FAULT
        sealed = None if folder == 'absent' else approval_seal.current_chain(project)
    except Exception as read_error:
        _report_quietly(read_error)
        return _FAULT
    if sealed is not None:
        return _FAULT
    if isinstance(error, approval_seal.SealUnusable):
        return _SEAL_UNUSABLE
    if error.cause == 'authority.store-reverted':
        refusal = approvals.records_refusal(error, project)
        if refusal is not None:
            return map_refusal(refusal)
    return _FAULT


def _report_quietly(error):
    try:
        strings.report_diagnostic(error)
    except Exception:
        # A failing diagnostic sink must not change the claim's answer.
        pass


def _public_result(result, root, project):
    if not isinstance(result, ProvisionResult):
        return result
    if result.ended_key_id is not None:
        try:
            files.delete_occupant_files(root, project, result.seat_id, result.ended_key_id)
        except OSError:
            # The old occupant is already ended. Its files cannot undo the replacement.
            pass
    reply = {'seat_address': result.seat_address, 'key_path': result.key_path}
    if result.boot_path is not None:
        reply['boot_path'] = result.boot_path
    return reply
