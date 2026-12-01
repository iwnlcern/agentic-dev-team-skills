import argparse
import base64
import io
import hashlib
import os
import sys
from pathlib import Path
import tempfile
import unittest

from relay_engine import cli, client, migrate, reconcile
from relay_engine.envelope import parse_draft
from relay_engine.ledger import admit, init_schema
from relay_engine.paths import Root, ensure_engine_dir
from relay_engine.render import render_relay
from relay_engine.tests.test_identity_matrix import cid_did


CID, DID = cid_did()


DRAFT = """## relay

ROLE: Planner
PHASE: PLAN
AUTHORITY: plan-only
DISPATCH_ID: reconcile-plan
RUN_ID: v29
CEREMONY_TIER: large
EVIDENCE_TARGET: E2
HUMAN_GATE_REQUIRED: no
FROM: v29-a.planner
TO: v29-a.implementer
SUBJECT: reconcile fixture

body
"""


class TestReconcile(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Root(self.temp.name)
        self.engine_fd = ensure_engine_dir(self.root.dirfd)
        self.ledger = init_schema(self.engine_fd, self.root.path)
        self.row = admit(
            self.ledger, self.root, parse_draft(DRAFT), DRAFT.encode(),
            "reconcile-sid")
        render_relay(self.ledger, self.root, self.row.seq)

    def tearDown(self):
        self.ledger.close()
        os.close(self.engine_fd)
        self.root.close()
        self.temp.cleanup()

    def test_verify_repairs_missing_and_detects_modified(self):
        path = Path(self.temp.name, self.row.rendered_path)
        path.unlink()
        result = reconcile.verify(self.ledger, self.root)
        self.assertEqual(path.read_bytes(), DRAFT.encode())
        self.assertIn("missing", [entry["event"]
                                  for entry in result["dispositions"]])
        path.write_bytes(b"changed")
        result = reconcile.verify(self.ledger, self.root)
        self.assertFalse(result["ok"])
        self.assertIn("modified", [entry["event"]
                                   for entry in result["dispositions"]])
        self.assertEqual(path.read_bytes(), b"changed")

    def test_four_projection_classes_share_reader_contract(self):
        self.ledger.executemany(
            "INSERT INTO projection_events("
            "relay_seq,target,event,digest,detail) VALUES(?,?,?,?,?)", [
                (self.row.seq, "relay", "conflict", "a" * 64,
                 self.row.rendered_path),
                (None, "index", "divergence", "b" * 64, "INDEX.md"),
                (None, "seats", "rendered", "c" * 64, "SEATS.md"),
                (None, "foreign-path", "divergence", "d" * 64,
                 "foreign/occupied.md"),
            ])
        entries = reconcile.projection_entries(self.ledger)[-4:]
        self.assertEqual({entry["target"]: entry["path"] for entry in entries}, {
            "relay": self.row.rendered_path,
            "index": "INDEX.md", "seats": "SEATS.md",
            "foreign-path": "foreign/occupied.md",
        })
        status = reconcile.status(self.ledger, {"state": "ready"})
        verified = reconcile.verify(self.ledger, self.root)
        for target in {"relay", "index", "seats", "foreign-path"}:
            self.assertIn(target, {entry["target"]
                                   for entry in status["projection_events"]})
            self.assertIn(target, {entry["target"]
                                   for entry in verified["dispositions"]})

    def test_pending_count_uses_projection_index(self):
        statements = []
        self.ledger.set_trace_callback(statements.append)
        try:
            reconcile.status(self.ledger, {"state": "ready"})
        finally:
            self.ledger.set_trace_callback(None)
        pending = [sql for sql in statements if
                   sql.startswith("SELECT COUNT(*) FROM relays r WHERE NOT EXISTS")]
        self.assertEqual(len(pending), 1)
        details = [row[3] for row in self.ledger.execute(
            "EXPLAIN QUERY PLAN " + pending[0])]
        self.assertTrue(any("SEARCH" in detail and
                            "ix_projection_events_relay_seq_event" in detail
                            for detail in details), details)

    def test_status_answer_unchanged(self):
        def add(suffix):
            text = DRAFT.replace("reconcile-plan", f"reconcile-{suffix}")
            return admit(self.ledger, self.root, parse_draft(text), text.encode(), suffix)

        repaired, conflicted = add("repaired"), add("conflicted")
        add("unrendered")
        self.ledger.executemany(
            "INSERT INTO projection_events(relay_seq,target,event,digest,detail) "
            "VALUES(?, 'relay', ?, ?, ?)", [
                (repaired.seq, "repaired", "a" * 64, repaired.rendered_path),
                (conflicted.seq, "conflict", "b" * 64, conflicted.rendered_path),
            ])
        state = {"state": "ready"}
        self.assertEqual(reconcile.status(self.ledger, state), {
            "daemon": state, "epoch": "active", "unadmitted": 0,
            "pending_renders": 2, "conflicts": 1,
            "projection_events": [
                {"target": "relay", "event": "rendered", "path": self.row.rendered_path,
                 "digest": hashlib.sha256(DRAFT.encode()).hexdigest()},
                {"target": "relay", "event": "repaired", "path": repaired.rendered_path,
                 "digest": "a" * 64},
                {"target": "relay", "event": "conflict", "path": conflicted.rendered_path,
                 "digest": "b" * 64},
            ],
        })

    def test_active_reconcile_admits_no_hand_file(self):
        from relay_engine.tests.test_e2e_chain import RelayProcess, SOURCE_ROOT, _relay_body

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary, "root")
            root.mkdir()
            process = RelayProcess([sys.executable, SOURCE_ROOT / "tools/relay"],
                                   os.environ, temporary)
            args = ("--root", str(root))
            process.run("daemon", "start", *args, "--run-id", "e2e",
                        "--seat", "e2e.orchestrator-planner")
            try:
                seat = "e2e.reconcile.planner"
                registered = process.run("seat", "register", seat, "--role", "Planner",
                                         "--dispatch", "e2e-reconcile-boot", *args,
                                         json_result=True)
                draft = root / ".engine" / "candidate.md"
                draft.write_text(_relay_body("Planner", "SITREP", "report-only",
                    "e2e-admitted", seat, "e2e.orchestrator-planner"))
                submitted = process.run("submit", str(draft), *args, "--key",
                    str(root / registered["key_path"]), json_result=True)["path"]
                before = process.run("show", submitted, *args, json_result=True)
                index = (root / "INDEX.md").read_bytes()
                data = _relay_body("Planner", "SITREP", "report-only", "e2e-unsubmitted",
                    seat, "e2e.orchestrator-planner").encode()
                for folder in ("lane", ".drafts/lane", ".adapter-submit.x"):
                    lane = root / folder
                    lane.mkdir(parents=True)
                    (lane / "SITREP-planner-20260808-010000.md").write_bytes(data)
                expected = [{"path": "lane/SITREP-planner-20260808-010000.md",
                             "body_sha256": hashlib.sha256(data).hexdigest()}]
                result = process.run("reconcile", *args, json_result=True)
                self.assertEqual(result["ingested"], [])
                self.assertEqual(result["unadmitted"], expected)
                self.assertEqual((root / "INDEX.md").read_bytes(), index)
                self.assertEqual(process.run("show", submitted, *args, json_result=True),
                                 before)
                self.assertEqual(hashlib.sha256((root / submitted).read_bytes()).hexdigest(),
                                 before["body_sha256"])
                self.assertEqual(process.run("reconcile", *args, json_result=True), result)
            finally:
                process.run("daemon", "stop", *args, check=False)

    def _legacy(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Root(temporary.name)
        self.addCleanup(root.close)
        fd = ensure_engine_dir(root.dirfd)
        self.addCleanup(os.close, fd)
        ledger = init_schema(fd, root.path)
        self.addCleanup(ledger.close)
        return root, ledger

    def test_reconcile_ingests_only_admissible_namespace(self):
        root, ledger = self._legacy()
        hand = DRAFT.replace("reconcile-plan", "hand-plan")
        lane = Path(root.path, "hand")
        lane.mkdir()
        path = lane / "PLAN-planner-20260808-010000.md"
        path.write_text(hand)
        Path(root.path, "notes.txt").write_text("inventory")
        receipt = migrate.check(ledger, root)
        self.assertIn("notes.txt", receipt["census"]["inventory"])
        self.assertEqual(migrate.cutover(ledger, root, receipt["receipt"])["imported"],
                         ["hand/PLAN-planner-20260808-010000.md"])
        self.assertEqual(migrate.check(ledger, root)["census"]["ingested"], 0)

    def test_reconcile_batch_is_atomic_and_path_ordered(self):
        root, ledger = self._legacy()
        lane = Path(root.path, "hand")
        lane.mkdir()
        for stamp in ("20260808-010002", "20260808-010001"):
            path = lane / ("PLAN-planner-%s.md" % stamp)
            path.write_text(DRAFT.replace("reconcile-plan",
                                          "batch-" + stamp))
        receipt = migrate.check(ledger, root)
        trace = []
        ledger.set_trace_callback(trace.append)
        try:
            result = migrate.cutover(ledger, root, receipt["receipt"])
        finally:
            ledger.set_trace_callback(None)
        self.assertEqual(result["imported"], [
            "hand/PLAN-planner-20260808-010001.md",
            "hand/PLAN-planner-20260808-010002.md"])
        self.assertEqual(sum(value == "BEGIN IMMEDIATE" for value in trace), 1)
        self.assertEqual(sum(value == "COMMIT" for value in trace), 1)

    def test_legacy_inert_startup_preserves_projections(self):
        self.ledger.execute(
            "INSERT INTO migration_events(event,digest,detail) "
            "VALUES('rollback',?,?)",
            ("e" * 64, migrate.rollback_detail("missing", "restored")))
        index = Path(self.temp.name, "INDEX.md")
        seats = Path(self.temp.name, "SEATS.md")
        index.write_bytes(b"legacy index\n")
        seats.write_bytes(b"legacy seats\n")
        reconcile.startup_recovery({"ledger": self.ledger,
                                    "root": self.root})
        self.assertEqual(index.read_bytes(), b"legacy index\n")
        self.assertEqual(seats.read_bytes(), b"legacy seats\n")

    def test_interrupted_rollback_restores_before_inert_reconcile(self):
        archive = Path(self.temp.name, ".engine", "archive")
        archive.mkdir()
        archived = b"restored legacy index\n"
        archive_path = ".engine/archive/index.archive"
        Path(self.temp.name, archive_path).write_bytes(archived)
        digest = __import__("hashlib").sha256(archived).hexdigest()
        self.ledger.execute(
            "INSERT INTO migration_events(event,digest,detail) "
            "VALUES('rollback',?,?)",
            (digest, migrate.rollback_detail(archive_path, "inert")))
        Path(self.temp.name, "INDEX.md").write_bytes(b"candidate\n")
        reconcile.startup_recovery({"ledger": self.ledger,
                                    "root": self.root})
        self.assertEqual(Path(self.temp.name, "INDEX.md").read_bytes(),
                         archived)
        self.assertIsNone(migrate.pending_rollback(self.ledger))


class _CapturedText:
    def __init__(self):
        self.buffer = io.BytesIO()

    def write(self, value):
        raise AssertionError("authored text reached verbatim stream")

    def flush(self):
        pass


class TestShowBody(unittest.TestCase):
    def test_show_body_byte_exact(self):
        self.assertEqual(CID, DID)
        body = b"\x00database-shaped\nraw\xff"
        real_request = client.request
        real_stdout = cli.sys.stdout
        client.request = lambda *args, **kwargs: {
            "seq": 1, "body_b64": base64.b64encode(body).decode("ascii")}
        captured = _CapturedText()
        cli.sys.stdout = captured
        try:
            with tempfile.TemporaryDirectory() as root:
                Path(root, ".engine").mkdir()
                args = argparse.Namespace(
                    root=root, target="1", body=True, timeout=1.0)
                self.assertEqual(cli.cmd_show(args), 0)
        finally:
            cli.sys.stdout = real_stdout
            client.request = real_request
        self.assertEqual(captured.buffer.getvalue(), body)

    def test_show_body_no_authored_text_route(self):
        self.assertNotIn("emit_verbatim", cli._report_command_error.__code__
                         .co_names)


if __name__ == "__main__":
    unittest.main()
