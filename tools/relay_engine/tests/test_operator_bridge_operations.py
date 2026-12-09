import unittest

from relay_engine import api_operator_bridge, api_platform


class PageOperationRegistryTests(unittest.TestCase):
    def test_page_allows_registered_dismiss_all(self):
        names = api_operator_bridge._PAGE_OPERATIONS
        self.assertIn(
            "queue.dismiss-all", names, f"page allowlist has {sorted(names)}"
        )
        self.assertNotIn("queue.dismiss_all", names)

    def test_page_allows_settings_read_and_write_through_matching_routes(self):
        self.assertIn('project.settings.get', api_operator_bridge._PAGE_READS)
        self.assertNotIn('project.settings.set', api_operator_bridge._PAGE_READS)
        self.assertIn('project.settings.set', api_operator_bridge._PAGE_OPERATIONS)
        self.assertNotIn('project.settings.get', api_operator_bridge._PAGE_OPERATIONS)

    def test_standing_allows_require_the_page_post_route(self):
        registry = api_platform.build_platform().registry
        for name in ('queue.allows', 'queue.revoke'):
            with self.subTest(name=name):
                self.assertIn(name, api_operator_bridge._PAGE_OPERATIONS)
                self.assertNotIn(name, api_operator_bridge._PAGE_READS)
                self.assertEqual(registry.operation(name).principal, 'operator')

    def test_every_page_operation_is_registered(self):
        registry = api_platform.build_platform().registry
        for name in sorted(api_operator_bridge._PAGE_OPERATIONS):
            with self.subTest(operation=name):
                self.assertIsNotNone(registry.operation(name), name)

    def test_every_page_read_is_registered(self):
        registry = api_platform.build_platform().registry
        for name in sorted(api_operator_bridge._PAGE_READS):
            with self.subTest(operation=name):
                self.assertIsNotNone(registry.operation(name), name)
