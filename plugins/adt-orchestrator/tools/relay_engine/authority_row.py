"""Run Authority's raisers from Platform's alpha supervisor."""

from relay_engine import raisers, strings, supervision
from relay_engine.api_principals import ServicePrincipal
from relay_engine.api_writer import WriterUnavailable


def build(context: supervision.RowContext) -> supervision.RowOutput:
    store, queue = context.store, context.queue
    principal = ServicePrincipal('authority_service')

    def run_pass(now_ms: int) -> None:
        if queue is None or not queue.runtime.ready:
            return
        for project in sorted(store.served_projects()):
            try:
                wants = store.read(project, lambda conn: raisers.read_wants(conn, project, now_ms))
            except WriterUnavailable as error:
                if error.reason != 'project_not_served':
                    raise
                strings.report_diagnostic(WriterUnavailable(error.reason))
                continue
            with raisers.bind_queue(queue, principal):
                try:
                    raisers.reconcile(wants)
                except RuntimeError as error:
                    # Authority refusal diagnostics contain only the cause kind.
                    strings.report_diagnostic(error)

    return supervision.RowOutput((
        supervision.WorkerSpec('authority_raisers', 'authority', 60, True, run_pass),
    ))


supervision.ROW_BUILDERS['authority'] = build
