"""Supervision's condition ownership and fixed notices over a real catalogue."""
import json
from pathlib import Path
import tempfile
import unittest

from relay_engine import api_principals, store_layout
from relay_engine.api_principals import ServicePrincipal
from relay_engine.operator_queue import component, kinds, notifier, records, saga
from relay_engine.tests.test_catalogue import P
from relay_engine.tests.test_queue_records import FileJobPort


INVALID = records.QueueRefusal('E_QUEUE_INVALID', 'subject_unresolved')
QUESTION_STALL = ("v3 has stopped turning agents' questions into items, so new questions "
                  "are not shown. Run adt engine status.")
RECONCILE_STALL = ("v3 has stopped finishing your answers, so an answer you gave may "
                   "not have reached its agent. Run adt engine status.")
LIVENESS_STALL = ("v3 has stopped checking whether agents get the relays sent to them, "
                  "so an agent that does not is not shown. Run adt engine status.")


class TestQueueSupervision(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / 'store'
        self.conn = store_layout.open_catalogue(root)
        self.addCleanup(self.conn.close)
        self.conn.execute("INSERT INTO project_routes (project_id,name,state,created_at) "
                          "VALUES (?, 'test', 'active', 0)", (P,)).close()
        self.conn.commit()
        self.assertIn('supervision', api_principals.SERVICE_NAMES)
        self.supervision = ServicePrincipal('supervision')
        self.internal = records.InternalWriter()
        self.port = FileJobPort(root)
        runtime = saga.QueueRuntime()
        runtime.ready = True
        self.now = 100
        self.service = component.QueueService(self.port, runtime, lambda: self.now)

    def raise_notice(self, subkind, key, operation, *, project=None):
        return self.service.run('queue.raise', {
            'kind': 'notice', 'subkind': subkind, 'project_id': project,
            'texts': {'sentence': 'The raiser supplied different text.'}, 'pins': {},
            'condition_key': {'kind': subkind, 'value': key}, 'operation_key': operation,
            'actor_address': None,
        }, self.supervision)

    def clear(self, item_id, subkind, key):
        return self.service.clear_condition(
            self.supervision, item_id, 'notice', subkind, None,
            {'kind': subkind, 'value': key})

    def snapshot(self):
        return tuple(self.conn.execute('SELECT * FROM ' + table + ' ORDER BY rowid').fetchall()
                     for table in ('queue_items', 'queue_notifications', 'queue_conditions',
                                   'queue_events', 'queue_receipts'))

    def notify(self, deliver):
        return notifier.notify_pass(self.port, deliver, self.now, notifier='notify-send')

    def notifier_unhealthy(self):
        request = records.RaiseRequest('question', None, P, {'subject': 'Q', 'body': 'B'},
                                       {}, 'q', 'raise-question')
        result = records.raise_item(self.conn, self.internal, request, self.now,
                                    enabled=kinds.ENABLED_TAGS)
        self.assertIsInstance(result, records.RaiseResult)
        self.conn.commit()

        def fail(_argv):
            raise OSError('no display in fixture')

        for attempt in range(5):
            self.now = 1000 + attempt * 1000000
            self.notify(fail)
        (item,) = self.service.open_condition_items(self.internal, None)
        self.assertEqual((item.subkind, item.condition_key), ('notifier_unhealthy', 'notifier'))
        return item.item_id

    def test_supervision_notifier_unhealthy_own_key(self):
        notifier_id = self.notifier_unhealthy()
        own = self.raise_notice('notifier_unhealthy', 'notify_worker', 'worker-failed')
        self.assertIsInstance(own, dict)
        states = dict(self.conn.execute("SELECT condition_key, item_id FROM queue_items "
                                       "WHERE subkind='notifier_unhealthy'"))
        self.assertEqual(len(states), 2)
        self.assertEqual(states, {'"notifier"': notifier_id, '"notify_worker"': own['item_id']})
        self.assertEqual(self.clear(own['item_id'], 'notifier_unhealthy', 'notify_worker'),
                         records.ClearResult('cleared'))
        before = self.snapshot()
        self.assertEqual(self.clear(notifier_id, 'notifier_unhealthy', 'notifier'), INVALID)
        self.assertEqual(self.snapshot(), before)
        self.now += 1000000
        self.notify(lambda _argv: None)
        self.assertEqual(self.service.open_condition_items(self.internal, None), [])
        self.assertEqual(self.conn.execute('SELECT state FROM queue_items WHERE item_id=?',
                                           (notifier_id,)).fetchone(), ('cleared',))

    def test_worker_stalled_rows(self):
        subkind, key = 'worker_stalled', 'queue_question_ingest'
        item = self.raise_notice(subkind, key, 'stall')['item_id']
        self.assertEqual(len(self.snapshot()[0]), 1)
        self.assertEqual(len(self.snapshot()[1]), 1)
        delivered = []
        self.notify(delivered.append)
        self.assertEqual(delivered, [['notify-send', '--', 'v3: supervision', QUESTION_STALL]])
        self.assertEqual(self.raise_notice(subkind, key, 'repeat')['item_id'], item)
        self.assertEqual(len(self.snapshot()[1]), 1)
        before = self.snapshot()
        request = records.RaiseRequest('notice', subkind, None, {'sentence': 'Wrong owner.'},
                                       {}, key, 'wrong-owner')
        self.assertEqual(records.raise_item(self.conn, self.internal, request, self.now,
                                    enabled=kinds.ENABLED_TAGS),
                         records.QueueRefusal('E_QUEUE_INVALID', 'kind_not_raisable'))
        self.assertEqual(self.raise_notice(subkind, 'queue_notify', 'wrong-key'), INVALID)
        statements = []
        self.conn.set_trace_callback(statements.append)
        try:
            result = records.raise_item(self.conn, self.supervision,
                records.RaiseRequest('notice', subkind, P, {'sentence': 'Wrong scope.'},
                                     {}, key, 'wrong-scope'), self.now, enabled=kinds.ENABLED_TAGS)
        finally:
            self.conn.set_trace_callback(None)
        self.assertEqual(result, INVALID)
        self.assertFalse(any('INSERT INTO QUEUE_ITEMS' in sql.upper() for sql in statements))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.clear(item, subkind, key), records.ClearResult('cleared'))

    def test_stall_text_replaces_raiser_text(self):
        for key, sentence in (('queue_reconcile', RECONCILE_STALL),
                              ('engine_liveness', LIVENESS_STALL)):
            with self.subTest(key=key):
                item = self.raise_notice('worker_stalled', key, key)['item_id']
                (stored,) = self.conn.execute('SELECT texts FROM queue_items WHERE item_id=?',
                                              (item,)).fetchone()
                self.assertEqual(json.loads(stored), {'sentence': sentence})
        deliveries = []
        self.notify(deliveries.append)
        self.assertCountEqual(deliveries, [
            ['notify-send', '--', 'v3: supervision', sentence]
            for sentence in (RECONCILE_STALL, LIVENESS_STALL)])

    def test_supervision_open_items_no_project(self):
        self.notifier_unhealthy()
        own = self.raise_notice('notifier_unhealthy', 'notify_worker', 'worker-failed')
        stall = self.raise_notice('worker_stalled', 'queue_reconcile', 'stall')
        self.assertCountEqual(self.service.open_condition_items(self.supervision, None), [
            records.OpenCondition('notice', 'notifier_unhealthy', 'notify_worker', own['item_id'],
                                  {}, 'pending'),
            records.OpenCondition('notice', 'worker_stalled', 'queue_reconcile', stall['item_id'],
                                  {}, 'pending'),
        ])
