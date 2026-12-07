"""Operation-local parsing contracts and a fresh-process submit memory witness."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
from datetime import datetime
import functools
import gc
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import tracemalloc
import unittest
from unittest import mock

from relay_engine import authority, judging, roster, rules
from relay_engine.envelope import parse_draft
from relay_engine.tests import test_admission_judging as fixtures


MIB = 1024 * 1024
SAMPLE = "FROM: p.planner\nTO: p.implementer\n"


def legacy_parse_caches():
    """Restore the three old memoizers and the predecessor reads they served."""
    def legacy_history_headers(text):
        # The fused history scan no longer reaches the cached helpers.
        # Route the same input through the base parsers in the control only.
        return rules.header_fields(text), set(rules.h27_occurrences(text, "DISPATCH_ID"))

    return mock.patch.multiple(
        rules,
        history_headers=legacy_history_headers,
        strip_fenced_blocks=functools.lru_cache(maxsize=16384)(
            rules._strip_fenced_blocks_uncached
        ),
        _header_fields_cached=functools.lru_cache(maxsize=16384)(
            rules._header_fields_uncached
        ),
        _h27_occurrences_cached=functools.lru_cache(maxsize=131072)(
            rules._h27_occurrences_uncached
        ),
    )


def measure_submits():
    fixture = fixtures.TestAdmissionJudging()
    fixture.setUp()
    try:
        digest = hashlib.sha256()
        for i in range(20_000):
            ident = f"predecessor-{i}"
            path = f"{ident}.md"
            raw = fixtures.body("SITREP", ident=ident, content="x" * 4096)
            digest.update(path.encode() + b"\0" + hashlib.sha256(raw).digest())
            fixture.seed(raw, path)
        rows, mean_bytes = fixture.ledger.execute(
            "SELECT count(*), avg(length(body)) FROM relays"
        ).fetchone()
        tracemalloc.start()
        try:
            gc.collect()
            baseline, _ = tracemalloc.get_traced_memory()
            measurements = []
            for i in range(3):
                tracemalloc.reset_peak()
                ident = f"measured-{i}"
                receipt = fixture.handler(fixtures.body("SITREP", ident=ident), sid=ident)
                if any(row["id"] == "judging.failed" for row in receipt["findings"]):
                    raise AssertionError("the real submit judge did not finish")
                del receipt
                gc.collect()
                retained, peak = tracemalloc.get_traced_memory()
                measurements.append({"retained": retained - baseline, "peak": peak - baseline})
        finally:
            tracemalloc.stop()
        return {"rows": rows, "mean_bytes": mean_bytes, "baseline": baseline,
                "fixture_sha256": digest.hexdigest(), "submits": measurements}
    finally:
        fixture.tearDown()


def replay(kind, root):
    """Output complete canonical-JSON witnesses from an immutable snapshot."""
    uri = (root / ".engine" / "ledger.db").as_uri() + "?mode=ro&immutable=1"

    def emit(seq, path, value):
        print(json.dumps({"seq": seq, "path": path, "result": value},
                         sort_keys=True, separators=(",", ":"), allow_nan=False),
              flush=True)

    with closing(sqlite3.connect(uri, uri=True)) as ledger:
        if kind == "judge":
            rows = ledger.execute(
                "SELECT seq, rendered_path, body FROM relays ORDER BY seq"
            ).fetchall()
            if len(rows) < 200:
                raise ValueError("the snapshot does not contain 200 relays")
            subjects = {row[0] for row in rows[-200:]}
            subjects.update(row[0] for row in rows if (row[0] - 1) % 250 == 0)
            top = roster.top_seat(ledger)
            for i, (seq, path, raw) in enumerate(rows):
                if seq in subjects:
                    known = frozenset({"operator", "orchestrator"} | {
                        item[0].lower() for item in ledger.execute(
                            "SELECT address FROM roster WHERE declared_at_seq < ? "
                            "UNION SELECT address FROM seat_events WHERE boot_relay_seq < ?",
                            (seq, seq),
                        )
                    })
                    envelope = parse_draft(raw.decode())
                    findings = judging.judge_candidate(
                        judging.Corpus(tuple(rows[:i]), known, top),
                        path, envelope, raw, artifact_root=root,
                        deadline=time.monotonic() + 5.0,
                    )
                    emit(seq, path, [asdict(finding) for finding in findings])
        else:
            targets = []
            for seq, path, phase, destinations in ledger.execute(
                "SELECT seq, rendered_path, phase, to_seats FROM relays "
                "WHERE phase IN ('IMPL', 'MERGE-GATE') ORDER BY seq DESC"
            ):
                seats = json.loads(destinations)
                if len(seats) == 1 and rules.is_implementer_address(seats[0]):
                    targets.append((seq, path, seats[0],
                                    "implement" if phase == "IMPL" else "merge"))
                    if len(targets) == 200:
                        break
            if len(targets) != 200:
                raise ValueError("the snapshot does not contain 200 qualified pairs")
            # The check's clock affects checked_at, not the process time budget.
            with mock.patch.object(authority, "datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(2026, 12, 5, 20)
                for seq, path, seat, action in reversed(targets):
                    emit(seq, path, authority.check(ledger, root, path, seat, action))


class TestJudgeMemory(unittest.TestCase):
    def test_submit_retains_no_relay_text(self):
        process = subprocess.run(
            [sys.executable, "-m", __name__, "measure"], text=True,
            capture_output=True, check=False,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        result = json.loads(process.stdout)
        print("judge-memory submit witness:", json.dumps(result, sort_keys=True), flush=True)
        self.assertGreaterEqual(result["rows"], 20_000)
        self.assertGreaterEqual(result["mean_bytes"], 4096)
        retained = [row["retained"] for row in result["submits"]]
        self.assertEqual(len(retained), 3)
        self.assertLess(max(retained), 16 * MIB, result)
        self.assertLess(retained[-1] - retained[0], 8 * MIB, result)

    def test_scope_budget_and_peak(self):
        joint = threading.Barrier(2, timeout=15)

        def witness(marker):
            with rules.parse_scope() as cache:
                entries = [f"{marker}-{i}" + "x" * (4 * MIB) for i in range(4)]
                for entry in entries[:3]:
                    self.assertEqual(rules.strip_fenced_blocks(entry), entry)
                oldest = cache.bytes_used
                # A hit makes the first value recent. Three entries fit,
                # but four exceed 32 MiB once keys and overhead are counted.
                rules.strip_fenced_blocks(entries[0])
                rules.strip_fenced_blocks(entries[3])
                self.assertGreater(oldest, 24 * MIB)
                self.assertEqual(cache.bytes_used, oldest)
                keys_before = tuple(cache.entries)
                self.assertEqual(tuple(key[1][0] for key in keys_before),
                                 (entries[2], entries[0], entries[3]))
                too_large = "y" * (17 * MIB)
                self.assertEqual(rules.strip_fenced_blocks(too_large), too_large)
                self.assertEqual(tuple(cache.entries), keys_before)
                self.assertLessEqual(cache.peak_bytes, 32 * MIB)
                joint.wait()
                return cache

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(witness, "first")
            second = pool.submit(witness, "second")
            self.assertIsNot(first.result(), second.result())

    def test_scope_is_per_thread_and_unwinds(self):
        both_open = threading.Barrier(2, timeout=15)

        def task(name):
            with self.assertRaisesRegex(ValueError, "unwind"):
                with rules.parse_scope() as outer:
                    rules.header_fields(f"FROM: {name}.planner")
                    self.assertTrue(outer.entries)
                    with rules.parse_scope() as inner:
                        self.assertIs(inner, outer)
                    both_open.wait()
                    self.assertTrue(outer.entries)
                    raise ValueError("unwind")
            self.assertFalse(outer.entries)
            self.assertEqual(outer.bytes_used, 0)
            rules.header_fields("FROM: outside.planner")
            with rules.parse_scope() as next_scope:
                self.assertFalse(next_scope.entries)
                self.assertIsNot(next_scope, outer)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(task, "first")
            second = pool.submit(task, "second")
            first.result()
            second.result()

    def test_authority_check_scope(self):
        observed = []

        def fail(*args):
            scope = getattr(rules._PARSE_SCOPE, "active", None)
            self.assertIsNotNone(scope, "authority.check never opened the outer parse scope")
            with rules.parse_scope() as nested:
                self.assertIs(nested, scope)
                self.assertFalse(nested.entries)
                self.assertEqual(authority._PARSE_CACHE.get(), {})
                rules.header_fields(SAMPLE)
                observed.append(nested)
                raise ValueError("check failed")

        with mock.patch.object(authority, "_check", side_effect=fail):
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, "check failed"):
                    authority.check(None, None, "unused", "p.implementer", "implement")
                self.assertFalse(observed[-1].entries)
                self.assertIsNone(getattr(rules._PARSE_SCOPE, "active", None))
                self.assertIsNone(authority._PARSE_CACHE.get())
        self.assertIsNot(observed[0], observed[1])

    def test_history_header_scan_does_not_fill_the_scope(self):
        text = (
            "FROM: first.planner\r\nFROM: ignored.planner\n"
            "  ```md\nTO: hidden.implementer\nDISPATCH_ID: hidden\n```\n"
            "lowercase: not a field\nTO: \tsecond.implementer \n"
            "PARENT_DISPATCH_ID: after\u2028PHASE: SITREP\n"
            "DISPATCH_ID: first\nDISPATCH_ID: duplicate\nDISPATCH_ID: first\n"
        )
        expected = {
            "FROM": "first.planner", "TO": "second.implementer",
            "PARENT_DISPATCH_ID": "after", "PHASE": "SITREP", "DISPATCH_ID": "first",
        }
        plain = text.replace("  ```md\nTO: hidden.implementer\nDISPATCH_ID: hidden\n```\n", "")
        raw = fixtures.body("SITREP")
        original_lineage = judging._candidate_lineage

        def witness(root, phases, candidates, result, by_id):
            self.assertEqual([row[3] for row in phases[:-1]], [expected, expected])
            self.assertEqual(by_id, {
                "first": phases[:-1], "duplicate": phases[:-1], "candidate": candidates,
            })
            keys = rules._PARSE_SCOPE.active.entries
            self.assertNotIn(("headers", (text,)), keys)
            self.assertNotIn(("headers", (plain,)), keys)
            self.assertNotIn(("fenced", (text,)), keys)
            return original_lineage(root, phases, candidates, result, by_id)

        corpus = judging.Corpus(((1, "fenced.md", text.encode()), (2, "plain.md", plain.encode())))
        with mock.patch.object(judging, "_candidate_lineage", side_effect=witness):
            judging.judge_candidate(
                corpus, "candidate.md", parse_draft(raw.decode()), raw,
                artifact_root=Path("."), deadline=time.monotonic() + 30,
            )

    def test_decorated_entrypoints_isolate_overlapping_scopes(self):
        raw = fixtures.body("SITREP")
        envelope = parse_draft(raw.decode())
        original_lineage = judging._candidate_lineage

        def judge():
            return judging.judge_candidate(
                judging.Corpus(()), "candidate.md", envelope, raw,
                artifact_root=Path("."), deadline=time.monotonic() + 30,
            )

        def check():
            return authority.check(None, None, "unused", "p.implementer", "implement")

        for entry, module, hook in (
            (check, authority, "_check"),
            (judge, judging, "_candidate_lineage"),
        ):
            with self.subTest(entry=entry.__name__):
                both_inside = threading.Barrier(2, timeout=15)
                peer_finished = threading.Event()
                worker = threading.local()
                scopes = [None, None]

                def witness(*args):
                    index = worker.index
                    scope = getattr(rules._PARSE_SCOPE, "active", None)
                    scopes[index] = scope
                    both_inside.wait()
                    self.assertIsNotNone(scope)
                    self.assertIsNot(scope, scopes[1 - index])
                    with rules.parse_scope() as nested:
                        self.assertIs(nested, scope)
                        rules.header_fields(SAMPLE)
                    if index == 0:
                        self.assertTrue(peer_finished.wait(timeout=15))
                        self.assertIs(rules._PARSE_SCOPE.active, scope)
                        self.assertTrue(scope.entries)
                        self.assertFalse(scopes[1].entries)
                    if module is judging:
                        return original_lineage(*args)
                    return {}

                def run(index):
                    worker.index = index
                    try:
                        entry()
                        self.assertIsNone(getattr(rules._PARSE_SCOPE, "active", None))
                        self.assertFalse(scopes[index].entries)
                    finally:
                        if index == 1:
                            peer_finished.set()

                with mock.patch.object(module, hook, side_effect=witness):
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        first = pool.submit(run, 0)
                        second = pool.submit(run, 1)
                        first.result()
                        second.result()


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "replay" and sys.argv[2] in ("judge", "authority"):
        replay(sys.argv[2], Path(sys.argv[3]).resolve())
    elif sys.argv[1:] == ["measure"]:
        if os.environ.get("RELAY_JUDGE_MEMORY_LEGACY") == "1":
            with legacy_parse_caches():
                print(json.dumps(measure_submits()))
        else:
            print(json.dumps(measure_submits()))
    else:
        raise SystemExit("usage: test_judge_memory.py measure | replay {judge,authority} SNAPSHOT")
