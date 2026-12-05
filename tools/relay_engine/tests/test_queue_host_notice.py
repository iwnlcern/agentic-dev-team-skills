"""Machine-wide host notice aggregation over real queue catalogue jobs."""
from contextlib import closing
from dataclasses import replace
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from relay_engine import api_definitions, api_delivery, api_service, store_layout
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.operator_queue import kinds, notice_text, operations, records
from relay_engine.tests import test_queue_records as fixtures
from relay_engine.tests.test_catalogue import P, Q, QUEUE_TABLES


KEY = {'host': 'codex', 'reason': 'monitor-tool'}


def session(index, project_id=P, address='some.planner'):
    return api_delivery.SessionState(f'session-{index}', project_id, f'seat-{index}', 1,
                                     address, 'codex', 'unavailable', 'monitor-tool', 90)


class TestHostNoticePass(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name) / 'store'
        self.conn = store_layout.open_catalogue(root)
        self.addCleanup(self.conn.close)
        for project, name in ((P, 'Payments'), (Q, 'Books')):
            self.conn.execute("INSERT INTO project_routes (project_id,name,state,created_at) "
                              "VALUES (?,?, 'active',0)", (project, name)).close()
        self.conn.commit()
        self.port = fixtures.FileJobPort(root)
        self.two = (session(1, Q, None), session(2, P, 'a.planner'))

    def run_pass(self, rows, projects=(P, Q), read=None):
        self.assertIsNotNone(importlib.util.find_spec('relay_engine.operator_queue.host_notice'),
                             'the host notice pass is absent')
        from relay_engine.operator_queue import host_notice

        if read is None:
            def read(selected):
                self.assertEqual(tuple(selected), projects)
                return tuple(row for row in rows if row.project_id in selected)
        host_notice.host_notice_pass(self.port, projects, 100, read)

    def rows(self, sql):
        with closing(self.conn.execute(sql)) as cursor:
            return cursor.fetchall()

    def snapshot(self):
        return {table: self.rows(f'SELECT * FROM {table} ORDER BY rowid')
                for table in sorted(QUEUE_TABLES)}

    def notices(self):
        return self.rows("SELECT item_id, state, condition_key, pins, project_id FROM queue_items "
                         "WHERE kind='notice' AND subkind='host_unavailable' ORDER BY raised_position")

    def rings(self):
        return [row[0] for row in self.rows('SELECT item_id FROM queue_notifications ORDER BY rowid')]

    def single(self, state='pending'):
        item, = self.notices()
        item_id, actual, key, pins, project = item
        self.assertEqual(actual, state)
        self.assertEqual(json.loads(key), KEY)
        self.assertIsNone(project)
        return item_id, json.loads(pins)

    def test_session_hosts_match_wire_and_have_sentences(self):
        wire_host, = (definition.shape for definition in api_definitions.platform_definitions().types
                      if definition.name == 'SessionHost')
        self.assertIsInstance(wire_host, api_definitions.LiteralSet)
        self.assertEqual(kinds.SESSION_HOSTS, frozenset(wire_host.values))
        self.assertEqual(set(notice_text.HOST_NOTICE_SENTENCES),
                         {(host, reason) for host in kinds.SESSION_HOSTS
                          for reason in kinds.UNAVAILABLE_REASONS})

    def test_two_unavailable_raise_one(self):
        self.run_pass(self.two, projects=(P,))
        self.assertEqual(self.notices(), [])
        self.run_pass(self.two)
        item, pins = self.single()
        self.assertEqual(pins, {'count': 2, 'seats': [
            {'project_id': P, 'seat_address': 'a.planner'},
            {'project_id': Q, 'seat_address': None},
        ]})
        self.assertEqual(self.rings(), [item])
        fields, = self.rows('SELECT fields FROM queue_items')
        self.assertIsNotNone(fields[0])
        self.assertEqual(json.loads(fields[0]), {'project_names': {P: 'Payments', Q: 'Books'}})

    def test_missing_route_leaves_the_seat_and_count_intact(self):
        self.conn.execute('DELETE FROM project_routes WHERE project_id=?', (Q,)).close()
        self.conn.commit()
        self.run_pass(self.two)
        _, pins = self.single()
        self.assertEqual(pins, {'count': 2, 'seats': [
            {'project_id': P, 'seat_address': 'a.planner'},
            {'project_id': Q, 'seat_address': None},
        ]})
        fields, = self.rows('SELECT fields FROM queue_items')
        self.assertIsNotNone(fields[0])
        self.assertEqual(json.loads(fields[0]), {'project_names': {P: 'Payments'}})

    def test_none_never_counts(self):
        one, two = self.two
        self.run_pass((one, replace(two, state=None, reason=None, state_at_ms=None)))
        self.assertEqual(self.notices(), [])
        self.run_pass(self.two)
        self.single()

    def test_repeat_pass_writes_nothing(self):
        self.run_pass(self.two)
        before = self.snapshot()
        with patch.object(self.port, 'catalogue', wraps=self.port.catalogue) as write:
            self.run_pass(self.two)
        write.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_clears_below_two(self):
        first, second = self.two
        for rows in ((first, replace(second, state='armed', reason=None)), (first,)):
            with self.subTest(rows=rows):
                self.run_pass(self.two)
                pending = self.notices()[-1][0]
                never = replace(session(3), state=None, reason=None, state_at_ms=None)
                before = self.snapshot()
                self.run_pass((*self.two, never))
                self.assertEqual(self.snapshot(), before)
                self.run_pass(rows)
                self.assertEqual(self.notices()[-1][:2], (pending, 'cleared'))
                self.assertEqual(self.rows('SELECT item_id FROM queue_conditions '
                                           'WHERE closed_at_ms IS NULL'), [])

    def test_dismissed_stays_quiet(self):
        self.run_pass(self.two)
        item, _ = self.single()
        result = self.port.catalogue(lambda conn: operations.dismiss(
            conn, OperatorPrincipal('page'), item, 1, 'dismiss-host', 101))
        self.assertEqual(result['state'], 'dismissed')
        before = self.snapshot()
        self.run_pass(self.two)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.rings(), [item])

    def test_reraise_after_clear_rings(self):
        self.run_pass(self.two)
        first, _ = self.single()
        self.run_pass(self.two[:1])
        self.run_pass(self.two)
        old, new = self.notices()
        self.assertEqual(old[:2], (first, 'cleared'))
        self.assertEqual(new[1], 'pending')
        self.assertNotEqual(first, new[0])
        self.assertEqual(self.rings(), [first, new[0]])

    def test_read_failure_changes_nothing(self):
        first, _ = self.two
        self.run_pass(self.two)
        original, _ = self.single()
        before = self.snapshot()
        def unavailable(_):
            raise OSError('injected read failure')
        with patch.object(self.port, 'catalogue', wraps=self.port.catalogue) as write:
            self.run_pass((), read=unavailable)
        write.assert_not_called()
        self.assertEqual(self.snapshot(), before)
        self.run_pass((first,))
        self.assertEqual(self.notices()[0][:2], (original, 'cleared'))
        self.run_pass(self.two)
        self.assertEqual(self.rings(), [original, self.notices()[1][0]])

    def test_seats_capped_at_twenty(self):
        rows = tuple(session(i, P, f'seat-{i:02}.planner') for i in reversed(range(23)))
        self.run_pass(rows)
        _, pins = self.single()
        self.assertEqual(pins, {'count': 23, 'seats': [
            {'project_id': P, 'seat_address': f'seat-{i:02}.planner'} for i in range(20)
        ]})

    def test_queue_pass_runs_host_pass(self):
        trace = []
        writer = object()
        runtime = SimpleNamespace(ready=True)
        service = SimpleNamespace(_queue=SimpleNamespace(port=self.port, runtime=runtime),
                                  writer=writer, clock=lambda: 100, is_stopping=lambda: False)

        def read(port, projects):
            trace.append(('host', port, list(projects)))
            raise OSError('injected delivery read failure')

        with (patch.object(api_service.ingest, 'question_ingest_pass',
                           side_effect=lambda port, projects, now: trace.append(('ingest', port, projects, now))),
              patch.object(api_delivery, 'open_session_states', side_effect=read),
              patch.object(api_service.saga, 'reconcile_pass',
                           side_effect=lambda port, rt, clock, *, stopping:
                           trace.append(('reconcile', port, rt, clock, stopping)))):
            before = self.snapshot()
            api_service.ApiService._queue_pass(service, {Q, P})
            self.assertEqual(trace, [('ingest', self.port, [P, Q], 100), ('host', writer, [P, Q]),
                                     ('reconcile', self.port, runtime, service.clock, service.is_stopping)])
            self.assertEqual(self.snapshot(), before)
            self.assertTrue(runtime.ready)

        with (patch.object(api_service.ingest, 'question_ingest_pass'),
              patch.object(api_delivery, 'open_session_states', return_value=self.two),
              patch.object(self.port, 'catalogue', side_effect=records.JobUnavailable('test writer')),
              patch.object(api_service.saga, 'reconcile_pass') as reconcile):
            with self.assertRaises(records.JobUnavailable):
                api_service.ApiService._queue_pass(service, {P, Q})
            self.assertFalse(runtime.ready)
            reconcile.assert_not_called()


if __name__ == '__main__':
    unittest.main()
