"""Reconcile Engine's doorbell predicate through the operator queue."""

from uuid import uuid4

from relay_engine import queries, strings, supervision
from relay_engine.api_principals import ServicePrincipal
from relay_engine.api_writer import WriterUnavailable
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


def build(context: supervision.RowContext) -> supervision.RowOutput:
    store, queue = context.store, context.queue
    principal = ServicePrincipal('engine_liveness')

    def run_pass(now_ms: int) -> None:
        if queue is None:
            return
        for project in sorted(store.served_projects()):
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
