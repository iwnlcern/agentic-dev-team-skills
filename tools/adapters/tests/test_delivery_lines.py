"""Task 7's renderer is shared by delivery and the later claim callers."""
import importlib
import importlib.util
import unittest


ROW = {"relay_id": "relay-01", "sender": "team.planner@project", "subject": "Review ready",
       "reoffer": "false"}
TAIL = " — read it with adt read relay-01"


class DeliveryLinesTests(unittest.TestCase):
    def module(self):
        name = "adapters.delivery_lines"
        self.assertIsNotNone(importlib.util.find_spec(name), "Task 7 arrival renderer is absent")
        return importlib.import_module(name)

    def test_arrival_line_names_id_and_read_command(self):
        render = self.module().arrival_line
        for sender, label in [(ROW["sender"], ROW["sender"]), ("operator", "operator"),
                              ("system", "system"), (None, "a closed team")]:
            with self.subTest(sender=sender):
                self.assertEqual(render({**ROW, "sender": sender}),
                                 f"relay: relay-01 from {label}: Review ready" + TAIL)
        self.assertNotIn("/legacy/relay.md", render({**ROW, "path": "/legacy/relay.md"}))

    def test_arrival_line_is_one_physical_line(self):
        render = self.module().arrival_line
        actual = render({**ROW, "subject": "Review\n\x1b[2Jready"})
        self.assertEqual(actual, "relay: relay-01 from team.planner@project: "
                         r"Review\u000a\u001b[2Jready" + TAIL)

    def test_overflow_line_names_adt(self):
        self.assertEqual(self.module().overflow_line(7), "and 7 more — run adt connect --list")
