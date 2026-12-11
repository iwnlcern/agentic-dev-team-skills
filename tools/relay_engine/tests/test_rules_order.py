import importlib.util
import os
import random
import shutil
import unittest
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory

from relay_engine import rules
from relay_engine.rules import relay_order_key


def _standalone():
    spec = importlib.util.spec_from_file_location(
        "v29_frozen_relay_lint", (Path(__file__).parents[2] / "relay-lint.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module



ROLES = Path(__file__).parents[2] / 'relay-lint-fixtures' / 'rolevocab'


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
        for lint in (rules, _standalone()):
            for name in ('02-review.md', 'SITREP-pair-planner-20261207-110000.md'):
                with self.subTest(lint=lint.__name__, name=name), TemporaryDirectory() as td:
                    root = Path(td).resolve()
                    a, b = root / 'a' / name, root / 'b' / name
                    for relay in (a, b):
                        relay.parent.mkdir()
                        relay.write_text('# Order fixture\n', encoding='utf-8')
                    self.assertEqual(lint.relay_order_key(a, root), lint.relay_order_key(b, root))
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
                                patch.object(lint, 'lint_file', wraps=lint.lint_file) as inspect:
                            lint.lint_relay_root(root)
                        self.assertGreater(
                            listing_calls, 0,
                            f"{lint.__name__} did not use the patched listing for order {order_index}",
                        )
                        self.assertEqual([call.args[0] for call in inspect.call_args_list], [a, b])

    def test_root_walk_independent_of_listing_order(self):
        with TemporaryDirectory() as td:
            root = Path(td).resolve()
            cases = ('RV5d-newvocab-designdoc-chain', 'RV5dneg-designdoc-no-approve')
            for case in cases:
                shutil.copytree(ROLES / case, root / case)
            files = sorted(root.rglob('*.md'))
            shuffled = files.copy()
            random.Random(1).shuffle(shuffled)
            actual_rglob = Path.rglob
            for lint in (rules, _standalone()):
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
                        verdict = lint.lint_relay_root(root)
                    self.assertGreater(
                        listing_calls, 0,
                        f"{lint.__name__} did not use the patched listing for order {order_index}",
                    )
                    verdicts.append((verdict.errors, verdict.warnings))
                with self.subTest(lint=lint.__name__):
                    self.assertEqual(verdicts[1:], [verdicts[0], verdicts[0]])
                    for case in cases:
                        self.assertIn(
                            f'{case}/03-plan.md: DESIGN-REVIEW parent must have DESIGN_REVIEW_VERDICT: approve',
                            verdicts[0][0],
                        )

    def test_tied_keys_never_precede(self):
        cases = (
            ('RV5d-newvocab-designdoc-chain', '02-design-review.md', '03-plan.md',
             "design-doc PLAN parent 'rv5d-review' does not resolve to a relay in this lineage"),
            ('RV5-new-vocab-chain', '02-plan-review.md', '03-dispatch.md',
             'is not earlier than the dispatch relay'),
        )
        for lint in (rules, _standalone()):
            for case, parent, child, diagnostic in cases:
                with self.subTest(lint=lint.__name__, case=case), TemporaryDirectory() as td:
                    root = Path(td)
                    shutil.copytree(ROLES / case, root, dirs_exist_ok=True)
                    self.assertFalse(any(diagnostic in error for error in lint.lint_relay_root(root).errors))
                    (root / 'a').mkdir()
                    (root / 'b').mkdir()
                    name = '02-equal.md'
                    (root / parent).rename(root / 'a' / name)
                    (root / child).rename(root / 'b' / name)
                    self.assertTrue(any(error.startswith(f'b/{name}: ') and diagnostic in error
                                        for error in lint.lint_relay_root(root).errors))
