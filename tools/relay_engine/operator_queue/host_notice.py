"""Keep one machine-wide notice per host and unavailable reason."""
from collections import defaultdict
from contextlib import closing
from uuid import uuid4

from relay_engine.operator_queue import kinds, notice_text, records


_SUBKIND = 'host_unavailable'


def _raise_with_project_names(conn, writer, request, now_ms):
    project_ids = sorted({seat['project_id'] for seat in request.pins['seats']})
    parameters = ','.join('?' for _ in project_ids)
    with closing(conn.execute('SELECT project_id, name FROM project_routes '
                              f'WHERE project_id IN ({parameters})', project_ids)) as cursor:
        names = dict(cursor)
    return records.raise_item(conn, writer, request, now_ms, enabled=kinds.ENABLED_TAGS,
                              fields={'project_names': names})


def host_notice_pass(port: records.JobPort, project_ids, now_ms, read_sessions) -> None:
    """A failed delivery read is not evidence that any condition recovered."""
    try:
        sessions = read_sessions(project_ids)
    except Exception:
        return

    groups = defaultdict(list)
    served = frozenset(project_ids)
    for row in sessions:
        if (row.project_id in served and row.state == 'unavailable'
                and row.host_kind in kinds.SESSION_HOSTS and row.reason in kinds.UNAVAILABLE_REASONS):
            groups[row.host_kind, row.reason].append((row.project_id, row.seat_address))
    active = {key for key, seats in groups.items() if len(seats) >= 2}

    writer = records.InternalWriter()
    open_conditions = port.read_catalogue(lambda conn: records.open_condition_items(conn, writer, None))
    existing = {(row.condition_key['host'], row.condition_key['reason']): row for row in open_conditions
                if row.kind == 'notice' and row.subkind == _SUBKIND}
    for key in sorted(existing.keys() - active):
        row = existing[key]
        result = port.catalogue(lambda conn: records.clear_condition(
            conn, writer, row.item_id, 'notice', _SUBKIND, None, row.condition_key, now_ms))
        if isinstance(result, records.QueueRefusal):
            raise RuntimeError('host notice clear refused: ' + result.cause_kind)

    for host, reason in sorted(active - existing.keys()):
        seats = sorted(groups[host, reason], key=lambda seat: (seat[0], seat[1] or '', seat[1] is not None))
        count = len(seats)
        listed = [{'project_id': project, 'seat_address': address}
                  for project, address in seats[:kinds.HOST_NOTICE_SEAT_LIMIT]]
        request = records.RaiseRequest(
            'notice', _SUBKIND, None, notice_text.host_notice_texts(host, reason, count),
            {'count': count, 'seats': listed}, {'host': host, 'reason': reason}, f'host-notice:{uuid4()}')
        result = port.catalogue(lambda conn: _raise_with_project_names(conn, writer, request, now_ms))
        if isinstance(result, records.QueueRefusal):
            raise RuntimeError('host notice raise refused: ' + result.cause_kind)
