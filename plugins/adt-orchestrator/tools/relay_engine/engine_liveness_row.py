"""Reconcile Engine's doorbell predicate through the operator queue, then file
the P9 liveness flags to the serving orchestrator-planners of each project."""

from contextlib import closing
from dataclasses import dataclass
import sqlite3
from typing import Callable
from uuid import uuid4

from relay_engine import api_writer, errors, queries, strings, submit, supervision
from relay_engine.api_principals import ServicePrincipal
from relay_engine.api_relay_reads_service import party_address
from relay_engine.api_writer import WriterUnavailable
from relay_engine.operator_queue import liveness
from relay_engine.operator_queue.records import JobUnavailable, QueueRefusal

_KIND = 'notice'
_SUBKIND = 'doorbell_off'


def _wanted(conn, project: str, now_ms: int):
    own_snapshot = not conn.in_transaction
    if own_snapshot:
        conn.execute('BEGIN').close()
    try:
        minutes = queries.project_settings(conn, project).values['doorbell_off_minutes']
        return queries.doorbell_off(conn, project, now_ms, minutes * 60_000)
    finally:
        if own_snapshot:
            conn.rollback()


def _report_refusal(result):
    if isinstance(result, QueueRefusal):
        strings.report_diagnostic(RuntimeError(result.cause_kind))


@dataclass(frozen=True)
class _P9Job:
    files: frozenset[str]
    run: Callable[[sqlite3.Connection], api_writer.JobOutcome]


def _p9_read(store, project: str, now_ms: int):
    """The read step: outside any writer job, with no transaction open."""
    def with_catalogue(catalogue):
        result = store.read(project, lambda ledger: liveness.p9_flags(
            catalogue, ledger, project, now_ms, read_source=store.read))
        names = {}
        if isinstance(result, liveness.P9Result):
            for origin in sorted({flag.origin_project_id for flag in result.flags} - {project}):
                with closing(catalogue.execute(
                        'SELECT name FROM project_routes WHERE project_id=?', (origin,))) as rows:
                    row = rows.fetchone()
                names[origin] = origin if row is None else row[0]
        return result, names
    return store.read_catalogue(with_catalogue)


def _is_local_seat(conn, project: str, party: str) -> bool:
    with closing(conn.execute(
            'SELECT 1 FROM seats s JOIN team_instances t ON t.id = s.team_instance_id'
            ' WHERE s.id = ? AND t.project_id = ?', (party, project))) as rows:
        return rows.fetchone() is not None


def _notice_text(conn, project: str, flag, condition, names, now_ms: int):
    if flag.origin_project_id == project:
        relay = strings.render('p9-notice-local-relay', handle=f'#{flag.handle}')
    else:
        relay = strings.render('p9-notice-foreign-relay', handle=f'#{flag.handle}',
                               project=names[flag.origin_project_id])
    party = (party_address(conn, condition.seat_id) if condition.seat_id is not None
             else condition.foreign_address)
    minutes = max(0, now_ms - flag.since_ms) // 60_000
    if condition.rule == 'unopened':
        subject = strings.render('p9-notice-unopened-subject', addressee=party,
                                 relay=relay, minutes=minutes)
    else:
        subject = strings.render('p9-notice-idle-subject', seat=party, relay=relay, minutes=minutes)
    return subject, strings.render('p9-notice-body')


def _p9_write(project: str, result, names, now_ms: int):
    """The write step: one job on P's ledger, run after the read has returned."""
    incomplete = result.incomplete

    def held(rule, seat_id):
        # An incomplete seat's idle evaluation is no evidence either way.
        return rule == 'idle' and seat_id in incomplete

    def run(conn):
        open_rows = {key: seat for key, seat, _ in queries.open_liveness_notices(conn, project)}
        serving = queries.serving_orchestrators(conn, project)
        wanted = {}
        for flag in result.flags:
            if _is_local_seat(conn, project, flag.seat_id):
                condition = submit.LivenessCondition(
                    flag.rule, flag.relay_id, flag.origin_project_id, seat_id=flag.seat_id)
            else:
                condition = submit.LivenessCondition(
                    flag.rule, flag.relay_id, flag.origin_project_id, foreign_address=flag.seat_id)
            wanted.setdefault(condition.key, (condition, flag))
        changed = 0
        for key, (condition, flag) in sorted(wanted.items()):
            if key in open_rows or held(condition.rule, condition.seat_id):
                continue
            recipients = tuple(seat for seat in serving
                               if not (condition.rule == 'idle' and seat == condition.seat_id))
            if not recipients:
                continue
            try:
                subject, body = _notice_text(conn, project, flag, condition, names, now_ms)
                submit.file_liveness_notice(conn, project, condition, recipients, subject, body,
                                            now_ms, restore_authorizer=None)
            except (ValueError, errors.EngineError, sqlite3.IntegrityError) as error:
                # The filer's savepoint leaves nothing of this condition behind.
                strings.report_diagnostic(error)
                continue
            changed += 1
        for key, seat in sorted(open_rows.items()):
            if key in wanted or held(key.split(':', 1)[0], seat):
                continue
            submit.clear_liveness_notice(conn, project, key, now_ms)
            changed += 1
        return api_writer.JobOutcome(bool(changed), changed)

    return run


def _p9_pass(store, projects, now_ms: int) -> None:
    for project in projects:
        try:
            result, names = _p9_read(store, project, now_ms)
        except WriterUnavailable as error:
            if error.reason != 'project_not_served':
                raise
            strings.report_diagnostic(WriterUnavailable(error.reason))
            continue
        if not isinstance(result, liveness.P9Result):
            # Unavailable, or a result without the incomplete set, is no evidence.
            continue
        try:
            outcome = store.submit(project, _P9Job(
                frozenset({store.ledger_file(project)}), _p9_write(project, result, names, now_ms)))
        except WriterUnavailable as error:
            if error.reason != 'project_not_served':
                raise
            strings.report_diagnostic(WriterUnavailable(error.reason))
            continue
        if outcome.fault is not None or isinstance(outcome.value, BaseException):
            strings.report_diagnostic(RuntimeError(outcome.fault or str(outcome.value)))


def build(context: supervision.RowContext) -> supervision.RowOutput:
    store, queue = context.store, context.queue
    principal = ServicePrincipal('engine_liveness')

    def run_pass(now_ms: int) -> None:
        projects = sorted(store.served_projects())
        if queue is not None:
            _doorbell_pass(projects, now_ms)
        _p9_pass(store, projects, now_ms)

    def _doorbell_pass(projects, now_ms: int) -> None:
        for project in projects:
            try:
                opened = queue.open_condition_items(principal, project)
                if isinstance(opened, QueueRefusal):
                    _report_refusal(opened)
                    continue
            except JobUnavailable as error:
                strings.report_diagnostic(JobUnavailable(error.reason))
                continue
            try:
                wanted = store.read(project, lambda conn: _wanted(conn, project, now_ms))
            except WriterUnavailable as error:
                if error.reason != 'project_not_served':
                    raise
                strings.report_diagnostic(WriterUnavailable(error.reason))
                continue

            active = {(item.condition_key['seat_id'], item.condition_key['generation']): item
                      for item in opened if (item.kind, item.subkind) == (_KIND, _SUBKIND)}
            desired = {(row.seat_id, row.generation): row for row in wanted}
            for key, row in desired.items():
                if key not in active:
                    subject = dict(seat_id=row.seat_id, generation=row.generation)
                    _report_refusal(queue.run('queue.raise', dict(
                        kind=_KIND, subkind=_SUBKIND, project_id=project,
                        texts={'sentence': 'A relay remains undelivered.'}, pins=subject,
                        condition_key=subject, actor_address=row.seat_address,
                        operation_key=str(uuid4())), principal))
            for key, item in active.items():
                if key not in desired:
                    _report_refusal(queue.clear_condition(
                        principal, item.item_id, _KIND, _SUBKIND, project, item.condition_key))

    return supervision.RowOutput((
        supervision.WorkerSpec('engine_liveness', 'platform', 60, True, run_pass),
    ))


supervision.ROW_BUILDERS['engine_liveness'] = build
