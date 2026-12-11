"""Keep one machine-wide notice per host and unavailable reason."""
from collections import defaultdict
from collections.abc import Mapping
from contextlib import closing
import json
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


def _session_read(read_sessions, project_ids):
    if read_sessions is None:
        return None
    try:
        return tuple(read_sessions(project_ids))
    except Exception:
        # A failed read is unknown, not evidence of recovery.
        return None


def _unavailable_pair(row):
    if (row.state == 'unavailable' and row.host_kind in kinds.SESSION_HOSTS
            and row.reason in kinds.UNAVAILABLE_REASONS):
        return row.host_kind, row.reason
    return None


def quiet_host_at_raise(read_sessions, request):
    key = request.condition_key
    if (request.project_id is None or not isinstance(key, Mapping)
            or not isinstance(key.get('seat_id'), str) or type(key.get('generation')) is not int):
        return None
    sessions = _session_read(read_sessions, (request.project_id,))
    matches = [row for row in sessions or ()
               if (row.project_id, row.seat_id, row.generation)
               == (request.project_id, key['seat_id'], key['generation'])]
    return _unavailable_pair(matches[0]) if len(matches) == 1 else None


def _held_doorbells(conn):
    return records._rows(conn,
        'SELECT n.item_id,n.revision,c.project_id,c.condition_key,c.closed_at_ms '
        'FROM queue_notifications n JOIN queue_conditions c ON c.item_id=n.item_id '
        "WHERE n.state='held' AND c.kind='notice' AND c.subkind='doorbell_off'")


def _settle_held(conn, retire, release, now_ms):
    for item, revision in retire:
        records._write(conn, "UPDATE queue_notifications SET state='retired' "
                       "WHERE item_id=? AND revision=? AND state='held'", (item, revision))
    for item, revision in release:
        # A concurrent liveness clear wins in the write job too.
        closed, = records._one(conn, 'SELECT closed_at_ms FROM queue_conditions WHERE item_id=?', (item,))
        state, due = ('retired', None) if closed is not None else ('pending', now_ms)
        records._write(conn, 'UPDATE queue_notifications SET state=?,next_attempt_at_ms=? '
                       "WHERE item_id=? AND revision=? AND state='held'", (state, due, item, revision))


def _advance_held(port, sessions, served, active, now_ms, gone_since):
    rows = port.read_catalogue(_held_doorbells)
    for stale in gone_since.keys() - {(item, rev) for item, rev, *_ in rows}:
        del gone_since[stale]
    current = defaultdict(list)
    for row in sessions or ():
        if row.project_id in served:
            current[row.project_id, row.seat_id, row.generation].append(row)
    retire, release = [], []
    for item, rev, project, raw_key, closed_at in rows:
        identity = item, rev
        if closed_at is not None:
            retire.append(identity)
            continue
        key = json.loads(raw_key)
        if not isinstance(key, dict):
            continue
        seat, generation = key.get('seat_id'), key.get('generation')
        if not isinstance(seat, str) or type(generation) is not int:
            continue
        matches = current[project, seat, generation]
        if len(matches) != 1:
            continue
        if _unavailable_pair(matches[0]) in active:
            gone_since.pop(identity, None)
        elif now_ms - gone_since.setdefault(identity, now_ms) >= 60_000:
            release.append(identity)
    if retire or release:
        port.catalogue(lambda conn: _settle_held(conn, retire, release, now_ms))
        for identity in retire + release:
            gone_since.pop(identity, None)


def host_notice_pass(port: records.JobPort, project_ids, now_ms, read_sessions, *, gone_since=None) -> None:
    sessions = _session_read(read_sessions, project_ids)
    served = frozenset(project_ids)
    gone_since = {} if gone_since is None else gone_since
    if sessions is None:
        _advance_held(port, sessions, served, set(), now_ms, gone_since)
        return

    groups = defaultdict(list)
    for row in sessions:
        pair = _unavailable_pair(row)
        if row.project_id in served and pair is not None:
            groups[pair].append((row.project_id, row.seat_address))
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

    _advance_held(port, sessions, served, active, now_ms, gone_since)
