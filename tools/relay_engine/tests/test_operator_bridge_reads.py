"""Shard guard: the lifecycle layer adds exactly one guarded page read."""
import unittest

from relay_engine import api_operator_bridge


class BridgeReadAllowlistTests(unittest.TestCase):
    def test_read_allowlist_closed(self):
        self.assertEqual(api_operator_bridge._PAGE_READS,
                         {'queue.list', 'queue.get', 'project.settings.get', 'engine.status'})
        self.assertEqual(api_operator_bridge._PAGE_OPERATIONS,
                         {'queue.answer', 'queue.dismiss', 'queue.open', 'queue.dismiss-all',
                          'project.settings.set', 'engine.stop', 'engine.project-stop',
                          'engine.project-start', 'queue.allows', 'queue.revoke'})
