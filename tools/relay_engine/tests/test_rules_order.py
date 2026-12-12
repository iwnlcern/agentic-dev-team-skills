import os
import random
import shutil
import unittest
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory

from relay_engine import rules
from relay_engine.rules import relay_order_key
from relay_engine.tests.test_judging import body


ROLES = Path(__file__).parents[2] / 'relay-engine-fixtures' / 'rules-order'


class TestOrderKey(unittest.TestCase):
    def test_stat_fallback_orders_by_path_not_mtime(self):
        with TemporaryDirectory() as td:
            root = Path(td)
            a, b = root / "a/same.md", root / "b/same.md"
            a.parent.mkdir()
            b.parent.mkdir()
            b.touch()
            a.touch()
            os.utime(b, (1, 1))
            os.utime(a, (2, 2))
            ordered = sorted([b, a], key=lambda p: relay_order_key(p, root))
            self.assertEqual(
                [p.relative_to(root).as_posix() for p in ordered],
                ["a/same.md", "b/same.md"],
            )

    def test_timestamped_names_keep_tier_zero(self):
        key = relay_order_key(Path("x/SITREP-planner-20260816-212040.md"))
        self.assertEqual(key[0], 0)

    def test_order_key_breaks_name_ties_by_path(self):
        for name in ('02-review.md', 'SITREP-pair-planner-20261207-110000.md'):
            with self.subTest(name=name), TemporaryDirectory() as td:
                root = Path(td).resolve()
                a, b = root / 'a' / name, root / 'b' / name
                for relay in (a, b):
                    relay.parent.mkdir()
                    relay.write_text('# Order fixture\n', encoding='utf-8')
                self.assertEqual(rules.relay_order_key(a, root), rules.relay_order_key(b, root))
                actual_rglob = Path.rglob
                for order_index, paths in enumerate(((b, a), (a, b))):
                    listing_calls = 0

                    def listing(path, pattern):
                        nonlocal listing_calls
                        if path == root and pattern == '*.md':
                            listing_calls += 1
                            return iter(paths)
                        return actual_rglob(path, pattern)

                    with patch.object(Path, 'rglob', listing), \
                            patch.object(rules, 'lint_file', wraps=rules.lint_file) as inspect:
                        rules.lint_relay_root(root)
                    self.assertGreater(
                        listing_calls, 0,
                        f"{rules.__name__} did not use the patched listing for order {order_index}",
                    )
                    self.assertEqual([call.args[0] for call in inspect.call_args_list], [a, b])

    def test_root_walk_independent_of_listing_order(self):
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            cases = ('RV5d-newvocab-designdoc-chain', 'RV5dneg-designdoc-no-approve')
            for case in cases:
                shutil.copytree(ROLES / case, root / case)
            # A-4b deleted the design-review lineage messages these cases pinned; a
            # row-truth pair carries the order-sensitive surviving message (Engine 172312).
            (root / 'row').mkdir()
            rows = 'ROW_TRUTH_CHECK: yes\nSCOPE_DIFF:\n- tools/x.py -> {}'
            for name, value in (('SITREP-pair-planner-20261013-120100.md', 'out'),
                                ('SITREP-pair-planner-20261013-120200.md', 'in')):
                (root / 'row' / name).write_bytes(body('SITREP', ident='row', extra=rows.format(value)))
            files = sorted(root.rglob('*.md'))
            shuffled = files.copy()
            random.Random(1).shuffle(shuffled)
            actual_rglob = Path.rglob
            verdicts = []
            for order_index, order in enumerate((files, files[::-1], shuffled)):
                listing_calls = 0

                def listing(path, pattern):
                    nonlocal listing_calls
                    if path == root and pattern == '*.md':
                        listing_calls += 1
                        return iter(order)
                    return actual_rglob(path, pattern)

                with patch.object(Path, 'rglob', listing):
                    verdict = rules.lint_relay_root(root)
                self.assertGreater(
                    listing_calls, 0,
                    f"{rules.__name__} did not use the patched listing for order {order_index}",
                )
                verdicts.append((verdict.errors, verdict.warnings))
            self.assertEqual(verdicts[1:], [verdicts[0], verdicts[0]])
            self.assertIn(
                "row/SITREP-pair-planner-20261013-120200.md: SCOPE_DIFF flips 'tools/x.py' from OUT in "
                "row/SITREP-pair-planner-20261013-120100.md to IN without a reconciliation evidence override",
                verdicts[0][0],
            )

    def test_tied_keys_verdict_independent_of_listing_order(self):
        # A-4b deleted the design-review and dispatch parent messages this test pinned
        # (Engine 172312, erratum 4). Two relays with tied order keys now carry a
        # surviving row-truth message, and the verdict must not depend on listing order.
        rows = 'ROW_TRUTH_CHECK: yes\nSCOPE_DIFF:\n- tools/x.py -> {}'
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / 'a').mkdir()
            (root / 'b').mkdir()
            name = '02-equal.md'
            first, second = root / 'a' / name, root / 'b' / name
            first.write_bytes(body('SITREP', ident='row', extra=rows.format('out')))
            second.write_bytes(body('SITREP', ident='row', extra=rows.format('in')))
            self.assertEqual(relay_order_key(first, root), relay_order_key(second, root))
            actual_rglob = Path.rglob
            verdicts = []
            for order in ([first, second], [second, first]):
                def listing(path, pattern, order=order):
                    if path == root and pattern == '*.md':
                        return iter(order)
                    return actual_rglob(path, pattern)
                with patch.object(Path, 'rglob', listing):
                    verdicts.append(rules.lint_relay_root(root).errors)
            self.assertEqual(verdicts[1], verdicts[0])
            self.assertTrue(any(error.startswith(f'b/{name}: SCOPE_DIFF flips') for error in verdicts[0]))
