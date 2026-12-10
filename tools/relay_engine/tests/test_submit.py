"""v3 submit pipeline (DD-v3-engine § 4, § 5, § 8, E-OP2; plan Task 4 with erratum 1)."""

import contextlib
import hashlib
from dataclasses import replace
import inspect
import os
import re
import sqlite3
import sys
import tempfile
import threading
import traceback
import unittest
import multiprocessing
from multiprocessing import resource_tracker
from pathlib import Path
from unittest import mock

from relay_engine import addresses, approvals
from relay_engine import errors
from relay_engine import header
from relay_engine import imports
from relay_engine import jcs
from relay_engine import refs
from relay_engine import schema
from relay_engine import submit
from relay_engine.tests.test_addresses import ACCEPTED, REFUSALS
from relay_engine.tests.test_refs import Repo, clean_git_environment, git

PROJECT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
PROJECT_Q = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
TEAMS = {"v3-engine": "t1", "v3-other": "t2", "v3": "t3"}
SEATS = {
    address: submit.SeatRef("seat-" + address, address, address.partition(".")[2],
                            TEAMS[address.partition(".")[0]], PROJECT)
    for address in ("v3-engine.planner", "v3-engine.implementer", "v3-other.planner",
                    "v3.orchestrator-planner")
}
SEATS["operator"] = submit.SeatRef(submit.OPERATOR_SEAT_ID, "operator", "operator", None, PROJECT)
FOREIGN = submit.SeatRef("seat-x", "v3-engine.planner@q", "planner", "t9", PROJECT_Q)


def platform_rows(conn):
    """The platform rows the engine's keys need (J3): projects p and q, one open team instance
    per fixture team, every fixture seat with an open occupant, and repository bivpak."""
    conn.executemany("INSERT INTO projects (id, name, created_at) VALUES (?, ?, 1)",
                     [(PROJECT, "p"), (PROJECT_Q, "q")])
    conn.executemany("INSERT INTO team_instances (id, project_id, name, level, opened_at,"
                     " opened_by) VALUES (?, ?, ?, 'pair', 1, 'operator')",
                     [(tid, PROJECT, name) for name, tid in TEAMS.items()] + [("t9", PROJECT_Q, "v3-engine")])
    for seat in [seat for seat in SEATS.values() if seat.team_instance_id] + [FOREIGN]:
        conn.execute("INSERT INTO seats (id, team_instance_id, role, state) VALUES (?, ?, ?,"
                     " 'occupied')", (seat.seat_id, seat.team_instance_id, seat.role))
        conn.execute("INSERT INTO seat_occupants (id, seat_id, key_id, key_verifier, issued_at)"
                     " VALUES (?, ?, ?, 'v', 1)", ("o-" + seat.seat_id, seat.seat_id,
                                                   "k-" + seat.seat_id))
    # the same name in q first, so a lookup that ignored the project would find it
    conn.execute(f"INSERT INTO repositories (id, project_id, name) VALUES ('repo-q', '{PROJECT_Q}', 'bivpak')")
    conn.execute("INSERT INTO repositories (id, project_id, name) VALUES ('repo-1', ?, 'bivpak')",
                 (PROJECT,))
    conn.commit()
PLANNER = SEATS["v3-engine.planner"]
IMPL = SEATS["v3-engine.implementer"]
OTHER = SEATS["v3-other.planner"]
ORCH = SEATS["v3.orchestrator-planner"]
TABLES = ("relays", "bodies", "recipients", "edges", "git_states", "bundles",
          "findings", "finding_events", "refusals")
GIT_STATE = submit.GitState("repo-1", "a" * 40, "main", 2, "0" * 64)


class FakeDirectory:
    def __init__(self, checkouts=None, repositories=None):
        self.checkouts = dict(checkouts or {})
        self.repositories = None if repositories is None else set(repositories)

    def has_repository(self, repo):
        return repo in (self.checkouts if self.repositories is None else self.repositories)

    def resolve(self, address, sender):
        seat = SEATS.get(address) or {FOREIGN.address: FOREIGN}.get(address)
        if seat is None:
            raise header.AddressRefused("no seat has this address in project %s" % sender.project_id)
        return seat

    def checkout(self, repo):
        return self.checkouts.get(repo)


def draft(kind="SITREP", to="v3-engine.planner", needs="none", subject="s", bundle="b1",
          parent=None, cc=None, verdict=None, refs=(), findings=(), fixes=(), resolves=(),
          body="body\n", answers=()):
    lines = ["KIND: " + kind, "TO: " + to]
    if cc:
        lines.append("CC: " + cc)
    if parent:
        lines.append("PARENT: " + parent)
    elif bundle:
        lines.append("BUNDLE: " + bundle)
    lines += ["ANSWERS: " + answer for answer in answers]
    if verdict:
        lines.append("VERDICT: " + verdict)
    lines += ["NEEDS: " + needs, "SUBJECT: " + subject]
    lines += ["REF: " + ref for ref in refs]
    lines += ["FINDING: " + finding for finding in findings]
    lines += ["FIXES: " + fix for fix in fixes]
    lines += ["RESOLVE: " + resolve for resolve in resolves]
    return ("\n".join(lines) + "\n\n" + body).encode("utf-8")


class ReportParentDiagnostics(unittest.TestCase):
    def test_report_parent_diagnostics_render_line_and_spelling(self):
        for code in ("E-PARENT-WRONG-KIND", "E-PARENT-NOT-GRANT"):
            with self.subTest(code=code):
                error = errors.error_for(code, line=4, value="#17")
                self.assertEqual((error.code, error.cls, error.params), (code, "integrity",
                                 {"line": 4, "value": "#17"}))
                self.assertIn("line 4: PARENT #17", error.cause)
                self.assertTrue(errors.explain_for(code))


class Store(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA foreign_keys = ON")
        schema.init_v3(self.conn)
        platform_rows(self.conn)
        self.clock = 1_700_000_000_000
        self.directory = FakeDirectory()
        self._submission_sequence = 0

    def now(self):
        return self.clock

    def ctx(self, sender=PLANNER, git_state=GIT_STATE, submission_key=None):
        if submission_key is None:
            self._submission_sequence += 1
            submission_key = "fixture-%d" % self._submission_sequence
        return submit.SubmitContext(sender, git_state, self.now, self.directory,
                                    submission_key=submission_key)

    def submit(self, data, sender=PLANNER, **kwargs):
        return submit.submit(self.conn, self.ctx(sender, **kwargs), data)

    def refused(self, code, data, sender=PLANNER, line=None):
        before = self.counts()
        with self.assertRaises(errors.EngineError) as caught:
            self.submit(data, sender)
        self.assertEqual(caught.exception.code, code, caught.exception.cause)
        after = self.counts()
        self.assertEqual(after.pop("refusals"), before.pop("refusals") + 1)
        self.assertEqual(after, before)  # no other row written
        row = self.conn.execute(
            "SELECT project_id, coalesce(seat_id, special), code, line, draft_sha256 FROM refusals"
            " ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(row[:3], (sender.project_id, sender.seat_id, code))
        self.assertEqual(row[4], hashlib.sha256(data).hexdigest())
        if line is not None:
            self.assertEqual(row[3], line)
        return caught.exception

    def counts(self):
        return {table: self.conn.execute("SELECT count(*) FROM %s" % table).fetchone()[0]
                for table in TABLES}

    def relay(self, relay_id):
        self.conn.row_factory = sqlite3.Row
        try:
            return dict(self.conn.execute("SELECT * FROM relays WHERE id = ?",
                                          (relay_id,)).fetchone())
        finally:
            self.conn.row_factory = None


class GitStore(Store):
    def setUp(self):
        super().setUp()
        clean_git_environment(self)


class TestAdmit(Store):
    def test_admit_writes_all_tables(self):
        clean_git_environment(self)
        repo = Repo({"src/a.py": "one\ntwo\nthree\n"})
        self.addCleanup(repo.close)
        self.directory.checkouts["bivpak"] = repo.path
        with tempfile.TemporaryDirectory() as name:
            check = Path(os.path.realpath(name)) / "check.txt"
            check.write_bytes(b"Ran 3 tests\nOK\n")
            request = self.submit(draft(kind="REVIEW", needs="review", to="v3-engine.implementer"))
            self.clock += 1
            reply = self.submit(draft(
                kind="REVIEW", verdict="must-revise", parent="#%d" % request.handle,
                to="v3-engine.planner", cc="v3.orchestrator-planner",
                refs=("file:" + str(check), "bivpak@main:src/a.py#L2", "#1"),
                findings=("blocking 1 the parser drops the second line",)),
                sender=IMPL)
        counts = self.counts()
        self.assertEqual(counts, {"relays": 2, "bodies": 2, "recipients": 3, "edges": 4,
                                  "git_states": 2, "bundles": 1, "findings": 1,
                                  "finding_events": 1, "refusals": 0})
        row = self.relay(reply.relay_id)
        self.assertEqual((row["handle"], row["kind"], row["verdict"], row["sender_seat_id"],
                          row["sender_role"], row["project_id"], row["team_instance_id"]),
                         (2, "REVIEW", "must-revise", IMPL.seat_id, "implementer", PROJECT, "t1"))
        self.assertEqual(row["body_sha256"], hashlib.sha256(b"body\n").hexdigest())
        self.assertEqual(self.conn.execute("SELECT body FROM bodies WHERE relay_id = ?",
                                           (reply.relay_id,)).fetchone()[0], b"body\n")
        edges = self.conn.execute(
            "SELECT kind, ordinal, target_type, spelling, target_relay_id, target_repository_name,"
            " target_commit, target_path, target_line_start, target_line_end, digest_at_submit"
            " FROM edges WHERE from_relay_id = ? ORDER BY kind, ordinal",
            (reply.relay_id,)).fetchall()
        commit = git(repo.path, "rev-parse", "main")
        blob = git(repo.path, "rev-parse", "main:src/a.py")
        self.assertEqual(edges, [
            ("parent", 1, "relay", "#1", request.relay_id, None, None, None, None, None, None),
            ("ref", 1, "path", "file:" + str(check), None, None, None, str(check), None, None,
             hashlib.sha256(b"Ran 3 tests\nOK\n").hexdigest()),
            ("ref", 2, "git", "bivpak@main:src/a.py#L2", None, "bivpak", commit, "src/a.py",
             2, 2, blob),
            ("ref", 3, "relay", "#1", request.relay_id, None, None, None, None, None, None),
        ])
        self.assertEqual(self.conn.execute(  # J3's id in the sender's project, not repo-q
            "SELECT target_repository_id FROM edges WHERE target_type = 'git'").fetchall(),
            [("repo-1",)])
        finding = self.conn.execute(
            "SELECT handle, raised_in, raiser_seat_id, severity, summary, status, bundle_id,"
            " (SELECT ordinal FROM edges WHERE id = check_edge_id) FROM findings").fetchone()
        self.assertEqual(finding, (1, reply.relay_id, IMPL.seat_id, "blocking",
                                   "the parser drops the second line", "open",
                                   self.relay(request.relay_id)["bundle_id"], 1))
        state = self.conn.execute("SELECT repository_id, head_commit, branch, dirty_paths,"
                                  " porcelain_sha256 FROM git_states WHERE id = ?",
                                  (row["git_state_id"],)).fetchone()
        self.assertEqual(state, ("repo-1", "a" * 40, "main", 2, "0" * 64))

    def test_fault_before_commit_leaves_nothing(self):
        before = self.counts()
        with mock.patch.object(submit, "_write_transitions", side_effect=RuntimeError("fault")):
            with self.assertRaises(RuntimeError):
                self.submit(draft())
        self.assertEqual(self.counts(), before)  # no relay rows and no refusal row
        self.assertFalse(self.conn.in_transaction)
        self.submit(draft())  # positive control: the same draft then admits
        self.assertEqual(self.counts()["relays"], 1)

    def test_git_state_optional(self):
        admitted = self.submit(draft(), git_state=submit.GitState(None, None, None, 0, "0" * 64))
        self.assertIsNone(self.relay(admitted.relay_id)["git_state_id"])
        self.assertEqual(self.counts()["git_states"], 0)

    def test_foreign_keys_required(self):  # O5
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        schema.init_v3(conn)
        platform_rows(conn)
        with self.assertRaises(ValueError):
            submit.submit(conn, self.ctx(), draft())
        with tempfile.TemporaryDirectory() as name:
            store = submit.open_store(os.path.join(name, "store"))
            try:
                self.assertEqual(store.execute("PRAGMA foreign_keys").fetchone(), (1,))
                platform_rows(store)
                submit.submit(store, self.ctx(), draft())  # positive control
            finally:
                store.close()


class TestLineage(Store):
    def test_parent_membership(self):
        to_planner = self.submit(draft(to="v3-engine.planner"), sender=OTHER)
        cc_planner = self.submit(draft(to="v3-engine.implementer", cc="v3-engine.planner"),
                                 sender=OTHER)
        by_planner = self.submit(draft(to="v3-engine.implementer"), sender=PLANNER)
        elsewhere = self.submit(draft(to="v3-engine.implementer"), sender=OTHER)
        for parent in (to_planner, cc_planner, by_planner):
            for spelling in ("#%d" % parent.handle, parent.relay_id):
                with self.subTest(parent=spelling):
                    self.submit(draft(parent=spelling), sender=PLANNER)
        error = self.refused("E-PARENT-NOT-MEMBER", draft(parent="#%d" % elsewhere.handle),
                             line=3)
        self.assertIn("#%d" % elsewhere.handle, error.cause)
        self.refused("E-PARENT-UNKNOWN", draft(parent="#99"), line=3)
        self.refused("E-PARENT-UNKNOWN", draft(parent="0190a1b2-c3d4-7e5f-8a9b-0123456789ab"),
                     line=3)

    def test_parent_in_another_project_unknown(self):
        foreign = FOREIGN
        other = self.submit(draft(), sender=foreign)
        self.refused("E-PARENT-UNKNOWN", draft(parent=other.relay_id), line=3)

    def test_bundle_inherited(self):
        root = self.submit(draft(bundle="b1"))
        child = self.submit(draft(parent="#%d" % root.handle))
        grandchild = self.submit(draft(parent="#%d" % child.handle))
        bundle = self.relay(root.relay_id)["bundle_id"]
        self.assertIsNotNone(bundle)
        self.assertEqual({self.relay(r.relay_id)["bundle_id"] for r in (child, grandchild)},
                         {bundle})
        self.assertEqual(self.conn.execute("SELECT project_id, team_instance_id, name,"
                                           " opened_by_seat_id FROM bundles").fetchall(),
                         [(PROJECT, "t1", "b1", PLANNER.seat_id)])
        # A2: a second root naming the bundle joins it
        again = self.submit(draft(bundle="b1"), sender=OTHER)
        self.assertEqual(self.relay(again.relay_id)["bundle_id"], bundle)
        other = self.submit(draft(bundle="b2"))
        self.assertNotEqual(self.relay(other.relay_id)["bundle_id"], bundle)
        self.assertEqual(self.counts()["bundles"], 2)
        # E2: BUNDLE beside PARENT is the parser's refusal
        data = draft(parent="#1").replace(b"PARENT: #1\n", b"PARENT: #1\nBUNDLE: b1\n")
        self.refused("E-FIELD-FORBIDDEN", data, line=4)

    def test_answered_by_set(self):
        request = self.submit(draft(to="v3-engine.implementer, v3-engine.planner", needs="act"),
                              sender=OTHER)
        first = self.submit(draft(parent="#1", to="v3-other.planner"), sender=IMPL)
        self.submit(draft(parent="#1", to="v3-other.planner"), sender=IMPL)
        rows = dict(self.conn.execute("SELECT seat_id, answered_by FROM recipients"
                                      " WHERE relay_id = ?", (request.relay_id,)).fetchall())
        self.assertEqual(rows, {IMPL.seat_id: first.relay_id, PLANNER.seat_id: None})

    def test_cc_not_delivered(self):
        admitted = self.submit(draft(to="v3-engine.implementer", cc="v3.orchestrator-planner"))
        rows = self.conn.execute("SELECT seat_id, role, delivered_at, opened_at, answered_by"
                                 " FROM recipients WHERE relay_id = ? ORDER BY role",
                                 (admitted.relay_id,)).fetchall()
        self.assertEqual(rows, [(ORCH.seat_id, "cc", None, None, None),
                                (IMPL.seat_id, "to", None, None, None)])


class TestRefusals(Store):
    def test_refusal_recorded(self):
        cases = (
            ("E-HEADER-UNKNOWN-KEY", b"KIND: SITREP\nROLE: x\n\nbody", 2),
            ("E-ADDRESS", draft(to="v3-engine.planner, v3-gone.planner"), 2),
            ("E-ADDRESS", draft(cc="v3-gone.reviewer"), 3),
            ("E-PARENT-UNKNOWN", draft(parent="#7"), 3),
            ("E-REF-UNRESOLVED", draft(refs=("#1", "nowhere@main:x")), 7),
            ("E-REF-UNRESOLVED", draft(refs=("#5",)), 6),
        )
        review = ["KIND: REVIEW", "TO: v3-engine.planner", "NEEDS: act", "SUBJECT: s",
                  "PARENT: #1", "VERDICT: must-revise"]
        cases += (  # PR-3 fold S12: the parser's and the rules' codes, each through submit()
            ("E-HEADER-CRLF", b"KIND: SITREP\r\nTO: v3-engine.planner\n\nbody", 1),
            ("E-HEADER-CONTROL", draft(subject="a\x0bb"), 5),
            ("E-FIELD-ENUM", draft(needs="soon"), 4),
            ("E-FIELD-SHAPE", draft(parent="#0"), 3),
            ("E-FINDING-NO-CHECK", ("\n".join(review + ["REF: #1", "FINDING: blocking 1 x"])
                                    + "\n\nbody").encode(), 8),
            ("E-REF-SPELLING", draft(refs=("nope",)), 6),
            ("E-PARENT-NOT-MEMBER", draft(parent="#2"), 3),
            ("E-FINDING-UNKNOWN", draft(resolves=("F9 withdrawn moot",)), 6),
        )
        self.submit(draft())  # handle 1 exists for the REF #1 control
        self.submit(draft(to="v3-other.planner"), sender=OTHER)  # #2, which PLANNER is not on
        for code, data, line in cases:
            with self.subTest(code=code, line=line):
                self.refused(code, data, line=line)

    def test_same_seat_twice_refused(self):
        self.directory.resolve = lambda address, sender: PLANNER
        self.refused("E-ADDRESS", draft(to="v3-engine.planner, v3-engine.implementer"), line=2)

    def test_home_expansion(self):  # fold R8
        with tempfile.TemporaryDirectory() as name:
            home = Path(os.path.realpath(name))
            (home / "notes.txt").write_bytes(b"n\n")
            with mock.patch.object(submit, "_home", return_value=str(home)), \
                    mock.patch.dict(os.environ, {"HOME": "/nonexistent"}):
                admitted = self.submit(draft(refs=("file:~/notes.txt",)))
                self.refused("E-REF-UNRESOLVED", draft(refs=("file:~/absent.txt",)), line=6)
        edge = self.conn.execute("SELECT spelling, target_path, digest_at_submit FROM edges"
                                 " WHERE from_relay_id = ?", (admitted.relay_id,)).fetchone()
        self.assertEqual(edge, ("file:~/notes.txt", str(home / "notes.txt"),
                                hashlib.sha256(b"n\n").hexdigest()))

    def test_home_is_the_password_entry(self):
        # the entry is mocked, so the assertion holds on a host whose uid has
        # none (the linux release leg's container); it still ignores $HOME
        with tempfile.TemporaryDirectory() as name:
            entry = mock.Mock(pw_dir=name)
            with mock.patch.dict(os.environ, {"HOME": "/nonexistent"}), \
                    mock.patch("pwd.getpwuid", return_value=entry) as getpwuid:
                self.assertEqual(submit._home(), os.path.realpath(
                    __import__("pwd").getpwuid(os.getuid()).pw_dir))
            self.assertEqual(getpwuid.call_args_list[0], mock.call(os.getuid()))

    def test_no_password_entry_refuses_home_path(self):  # PR-3 fold Q1(a)
        missing = KeyError("getpwuid(): uid not found: %d" % os.getuid())
        with mock.patch("pwd.getpwuid", side_effect=missing):
            error = self.refused("E-REF-UNRESOLVED", draft(refs=("file:~/notes.txt",)), line=6)
            self.assertIn("no home directory in the password database", error.cause)
            self.submit(draft())  # control: a draft with no ~/ path still admits


class TestReferenceRemedies(GitStore):
    def test_relay_ref_miss_gives_relay_remedy(self):
        for spelling, reason in (("#1@zz", "no project zz"),
                                 ("#9@p", "no relay #9 in project p")):
            with self.subTest(spelling=spelling):
                error = self.refused("E-REF-UNRESOLVED", draft(refs=(spelling,)), line=6)
                self.assertEqual(error.as_dict(), {
                    "code": "E-REF-UNRESOLVED", "cls": "integrity",
                    "cause": f"REF {spelling} does not resolve: {reason}",
                    "remedy": "correct the relay handle or project name, or cite a relay that has been filed",
                })

    def test_local_parent_miss_names_no_test_only_query(self):
        for spelling in ("#99", "0190a1b2-c3d4-7e5f-8a9b-0123456789ab"):
            with self.subTest(spelling=spelling):
                error = self.refused("E-PARENT-UNKNOWN", draft(parent=spelling), line=3)
                self.assertEqual(error.as_dict(), {
                    "code": "E-PARENT-UNKNOWN", "cls": "integrity",
                    "cause": f"line 3: PARENT {spelling} names no relay in this project",
                    "remedy": "name a handle or UUID of a relay in this project; adt inbox lists the relays sent to you",
                })

    def test_file_ref_miss_keeps_file_remedy(self):
        repo = Repo({"present.txt": "content\n"})
        self.addCleanup(repo.close)
        self.directory.checkouts["bivpak"] = repo.path
        commit = git(repo.path, "rev-parse", "HEAD")
        for spelling in (f"bivpak@{commit}:absent.txt", f"file:{repo.path}/absent.txt"):
            with self.subTest(spelling=spelling):
                error = self.refused("E-REF-UNRESOLVED", draft(refs=(spelling,)), line=6)
                self.assertEqual((error.cls, error.remedy_key, error.remedy), (
                    "integrity", "error-ref-unresolved-remedy",
                    "commit the file, or correct the repository, revision or path",
                ))


class TestIds(Store):
    def test_ids_monotonic_same_ms(self):
        admitted = [self.submit(draft()) for _ in range(1000)]
        self.assertEqual([a.handle for a in admitted], list(range(1, 1001)))
        ids = [a.relay_id for a in admitted]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(set(ids)), 1000)
        times = [a.created_at_ms for a in admitted]
        self.assertTrue(all(b > a for a, b in zip(times, times[1:])))
        self.assertEqual(times[0], self.clock)

    def test_handles_per_project(self):
        foreign = FOREIGN
        self.assertEqual(self.submit(draft()).handle, 1)
        self.assertEqual(self.submit(draft(), sender=foreign).handle, 1)
        self.assertEqual(self.submit(draft()).handle, 2)

    def test_clock_going_back_still_increases(self):
        first = self.submit(draft())
        self.clock -= 5000
        second = self.submit(draft())
        self.assertGreater(second.created_at_ms, first.created_at_ms)
        self.assertGreater(second.relay_id, first.relay_id)

    def test_new_uuid7(self):
        shape = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
        last = None
        for now in (5, 5, 5, 4, 6):
            value = submit.new_uuid7(now, last)
            self.assertRegex(value, shape)
            if last is not None:
                self.assertGreater(value, last)
            last = value
        self.assertEqual(int(submit.new_uuid7(0x0123456789AB).replace("-", "")[:12], 16),
                         0x0123456789AB)
        top = "%08x-%04x-7fff-bfff-ffffffffffff" % (0x00000001, 0x0000)
        self.assertGreater(submit.new_uuid7(1, top), top)  # counter overflow moves to the next ms


class TestFindings(Store):
    def setUp(self):
        super().setUp()
        self.check = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.check))
        (self.check / "out.txt").write_bytes(b"FAILED\n")
        request = self.submit(draft(kind="REVIEW", needs="review", to="v3-engine.implementer"))
        self.review = self.submit(draft(
            kind="REVIEW", verdict="must-revise", parent="#%d" % request.handle,
            refs=("file:%s/out.txt" % self.check,),
            findings=("blocking 1 first", "advisory second")), sender=IMPL)

    def status(self, handle):
        return self.conn.execute("SELECT status, fixed_commit, resolved_in, reason FROM findings"
                                 " WHERE handle = ?", (handle,)).fetchone()

    def fold(self, fixes, sender=PLANNER):
        return self.submit(draft(kind="REVIEW-FOLD", parent="#%d" % self.review.handle,
                                 to="v3-engine.implementer", fixes=fixes), sender=sender)

    def resolve(self, resolves, sender=IMPL, parent=None):
        return self.submit(draft(parent=parent or "#%d" % self.review.handle,
                                 to="v3-engine.planner", resolves=resolves), sender=sender)

    def test_finding_lifecycle(self):
        commit = "c" * 40
        fold = self.fold(("F1 " + commit,))
        self.assertEqual(self.status(1), ("fixed", commit, None, None))
        self.resolve(("F1 fix-refused the second line still drops",))
        self.assertEqual(self.status(1)[0], "open")
        self.fold(("F1 " + "d" * 40,))
        accepted = self.resolve(("F1 fix-accepted now kept",))
        self.assertEqual(self.status(1), ("fix-accepted", "d" * 40, accepted.relay_id, "now kept"))
        withdrawn = self.resolve(("F2 withdrawn reading only",))
        self.assertEqual(self.status(2), ("withdrawn", None, withdrawn.relay_id, "reading only"))
        events = self.conn.execute("SELECT f.handle, e.transition, e.from_status, e.to_status"
                                   " FROM finding_events e JOIN findings f ON f.id = e.finding_id"
                                   " ORDER BY e.id").fetchall()
        self.assertEqual(events, [
            (1, "raised", "open", "open"), (2, "raised", "open", "open"),
            (1, "fixes", "open", "fixed"), (1, "fix-refused", "fixed", "open"),
            (1, "fixes", "open", "fixed"), (1, "fix-accepted", "fixed", "fix-accepted"),
            (2, "withdrawn", "open", "withdrawn")])
        self.assertIsNotNone(fold)

    def test_resolve_needs_raiser_or_orchestrator(self):
        self.fold(("F1 " + "c" * 40,))
        own = self.submit(draft(to="v3-engine.implementer"), sender=OTHER)
        self.refused("E-RESOLVE-NOT-RAISER", draft(
            parent=own.relay_id, to="v3-engine.implementer",
            resolves=("F1 fix-accepted looks fine",)), sender=OTHER, line=6)
        # OTHER was not addressed by the review, so it names a relay addressed to it
        self.resolve(("F1 fix-accepted the orchestrator accepts",), sender=ORCH,
                     parent=self.submit(draft(to="v3.orchestrator-planner"), sender=IMPL).relay_id)
        self.assertEqual(self.status(1)[0], "fix-accepted")

    def test_resolve_state_and_unknown(self):
        self.refused("E-RESOLVE-STATE", draft(parent="#%d" % self.review.handle,
                                               to="v3-engine.planner",
                                               resolves=("F1 fix-accepted not fixed yet",)),
                     sender=IMPL, line=6)
        self.refused("E-FINDING-UNKNOWN", draft(kind="REVIEW-FOLD",
                                                parent="#%d" % self.review.handle,
                                                to="v3-engine.implementer",
                                                fixes=("F9 " + "c" * 40,)), line=6)
        self.resolve(("F2 withdrawn reading only",))
        self.refused("E-RESOLVE-STATE", draft(kind="REVIEW-FOLD",
                                              parent="#%d" % self.review.handle,
                                              to="v3-engine.implementer",
                                              fixes=("F2 " + "c" * 40,)), line=6)


    def raise_finding(self):
        """A fresh review by IMPL with one blocking finding; its handle text."""
        request = self.submit(draft(kind="REVIEW", needs="review", to="v3-engine.implementer"))
        review = self.submit(draft(
            kind="REVIEW", verdict="must-revise", parent="#%d" % request.handle,
            refs=("file:%s/out.txt" % self.check,), findings=("blocking 1 x",)), sender=IMPL)
        return "F%d" % self.conn.execute("SELECT handle FROM findings WHERE raised_in = ?",
                                         (review.relay_id,)).fetchone()[0], review

    def bring(self, status):
        handle, review = self.raise_finding()
        steps = {"open": [], "fixed": ["fixes"], "fix-accepted": ["fixes", "fix-accepted"],
                 "withdrawn": ["withdrawn"]}[status]
        for step in steps:
            if step == "fixes":
                self.fold((handle + " " + "c" * 40,))
            else:
                self.resolve((handle + " " + step + " r",), parent="#%d" % review.handle)
        return handle, review

    def test_every_transition_pinned(self):  # PR-3 fold S4 (M1, M2, M14), DD § 8
        allowed = {("fixes", "open"): "fixed", ("fix-accepted", "fixed"): "fix-accepted",
                   ("fix-refused", "fixed"): "open", ("withdrawn", "open"): "withdrawn",
                   ("withdrawn", "fixed"): "withdrawn"}
        for transition in ("fixes", "fix-accepted", "fix-refused", "withdrawn"):
            for status in ("open", "fixed", "fix-accepted", "withdrawn"):
                with self.subTest(transition=transition, status=status):
                    handle, review = self.bring(status)
                    number = int(handle[1:])
                    if transition == "fixes":
                        data = draft(kind="REVIEW-FOLD", parent="#%d" % review.handle,
                                     to="v3-engine.implementer", fixes=(handle + " " + "e" * 40,))
                        sender = PLANNER
                    else:
                        data = draft(parent="#%d" % review.handle, to="v3-engine.planner",
                                     resolves=(handle + " " + transition + " why",))
                        sender = IMPL
                    if (transition, status) not in allowed:
                        self.refused("E-RESOLVE-STATE", data, sender=sender, line=6)
                        self.assertEqual(self.status(number)[0], status)
                        continue
                    admitted = self.submit(data, sender=sender)
                    to_status, fixed, resolved_in, reason = self.status(number)
                    self.assertEqual(to_status, allowed[(transition, status)])
                    closed = to_status in ("fix-accepted", "withdrawn")
                    self.assertEqual(resolved_in, admitted.relay_id if closed else None)
                    if transition == "fixes":
                        self.assertEqual(fixed, "e" * 40)
                    else:
                        self.assertEqual(reason, "why")

    def test_check_edge_is_the_cited_ref(self):  # panel survivor M6
        with tempfile.NamedTemporaryFile(dir=self.check, delete=False) as handle:
            handle.write(b"second check\n")
        request = self.submit(draft(kind="REVIEW", needs="review", to="v3-engine.implementer"))
        review = self.submit(draft(
            kind="REVIEW", verdict="must-revise", parent="#%d" % request.handle,
            refs=("file:%s/out.txt" % self.check, "file:" + handle.name),
            findings=("blocking 2 second", "blocking 1 first")), sender=IMPL)
        self.assertEqual(self.conn.execute(
            "SELECT f.summary, e.ordinal FROM findings f JOIN edges e ON e.id = f.check_edge_id"
            " WHERE f.raised_in = ? ORDER BY f.handle", (review.relay_id,)).fetchall(),
            [("second", 2), ("first", 1)])

    def test_status_carried_across_lines(self):  # PR-3 fold S4 (M15)
        self.fold(("F1 " + "c" * 40,))
        self.refused("E-RESOLVE-STATE", draft(
            parent="#%d" % self.review.handle, to="v3-engine.planner",
            resolves=("F1 fix-refused not yet", "F1 fix-accepted now")), sender=IMPL, line=7)
        both = self.resolve(("F1 fix-refused not yet", "F1 withdrawn moot"))
        self.assertEqual(self.status(1), ("withdrawn", "c" * 40, both.relay_id, "moot"))

    def ordered(self, *lines):
        head = ["KIND: REVIEW-FOLD", "TO: v3-engine.planner",
                "PARENT: #%d" % self.review.handle, "NEEDS: none", "SUBJECT: s"]
        return ("\n".join(head + list(lines)) + "\n\nbody\n").encode("utf-8")

    def events(self, relay_id):
        return self.conn.execute(
            "SELECT f.handle, e.transition, e.from_status, e.to_status FROM finding_events e"
            " JOIN findings f ON f.id = e.finding_id WHERE e.relay_id = ? ORDER BY e.id",
            (relay_id,)).fetchall()

    def test_header_line_order(self):  # PR-3 fold S8
        self.refused("E-RESOLVE-STATE", self.ordered("RESOLVE: F1 withdrawn moot",
                                                     "FIXES: F1 " + "c" * 40), sender=IMPL, line=7)
        fixed_then = self.submit(self.ordered("FIXES: F1 " + "c" * 40, "RESOLVE: F1 withdrawn moot"),
                                 sender=IMPL)
        self.assertEqual(self.events(fixed_then.relay_id),
                         [(1, "fixes", "open", "fixed"), (1, "withdrawn", "fixed", "withdrawn")])
        handle, review = self.bring("fixed")
        self.review = review
        refused_then = self.submit(self.ordered("RESOLVE: %s fix-refused again" % handle,
                                                "FIXES: %s %s" % (handle, "d" * 40)), sender=IMPL)
        number = int(handle[1:])
        self.assertEqual(self.events(refused_then.relay_id),
                         [(number, "fix-refused", "fixed", "open"), (number, "fixes", "open", "fixed")])
        self.assertEqual(self.status(number), ("fixed", "d" * 40, None, "again"))


class TestProjectScope(Store):  # PR-3 fold S5: one witness per project filter
    def test_bundle_name_per_project(self):  # M3
        mine = self.submit(draft(bundle="b1"))
        theirs = self.submit(draft(bundle="b1"), sender=FOREIGN)
        self.assertNotEqual(self.relay(mine.relay_id)["bundle_id"],
                            self.relay(theirs.relay_id)["bundle_id"])
        self.assertEqual(sorted(self.conn.execute("SELECT project_id, name FROM bundles")),
                         [(PROJECT, "b1"), (PROJECT_Q, "b1")])

    def test_handle_per_project(self):  # M4
        self.submit(draft(), sender=FOREIGN)  # q's #1 is the store's first row
        mine = self.submit(draft(to="v3-engine.implementer"))
        child = self.submit(draft(parent="#1", refs=("#1",)))
        self.assertEqual(self.relay(child.relay_id)["parent_id"], mine.relay_id)
        self.assertEqual(self.conn.execute(
            "SELECT target_relay_id FROM edges WHERE from_relay_id = ? AND kind = 'ref'",
            (child.relay_id,)).fetchone()[0], mine.relay_id)

    def test_ref_names_its_project(self):  # M5
        self.submit(draft(), sender=FOREIGN)
        q2 = self.submit(draft(), sender=FOREIGN)
        self.submit(draft())
        p2 = self.submit(draft())
        cites = self.submit(draft(refs=("#2@q", "#2@p", "#2")))
        self.assertEqual([row[0] for row in self.conn.execute(
            "SELECT target_relay_id FROM edges WHERE from_relay_id = ? ORDER BY ordinal",
            (cites.relay_id,))], [q2.relay_id, p2.relay_id, p2.relay_id])

    def test_ref_suffix_is_the_project_name(self):
        project_id = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        name = "handle-repro"
        self.conn.execute("INSERT INTO projects (id, name, created_at) VALUES (?, ?, 1)",
                          (project_id, name))
        self.conn.execute(
            "INSERT INTO team_instances (id, project_id, name, level, opened_at, opened_by)"
            " VALUES ('t-ref', ?, 'v3-engine', 'pair', 1, 'operator')", (project_id,))
        self.conn.executemany(
            "INSERT INTO seats (id, team_instance_id, role, state) VALUES (?, 't-ref', ?, 'vacant')",
            [("ref-planner", "planner"), ("ref-implementer", "implementer")])
        self.conn.commit()
        self.directory = submit.TableDirectory(self.conn, project_id)
        sender = submit.SeatRef("ref-planner", PLANNER.address, "planner", "t-ref", project_id)
        to = IMPL.address
        self.submit(draft(to=to))
        p2 = self.submit(draft(to=to))
        self.submit(draft(to=to), sender=sender)
        named2 = self.submit(draft(to=to), sender=sender)
        cited = self.submit(draft(to=to, refs=(f"#2@{name}", "#2@p")), sender=sender)
        self.assertEqual(self.conn.execute(
            "SELECT target_relay_id FROM edges WHERE from_relay_id = ? ORDER BY ordinal",
            (cited.relay_id,)).fetchall(), [(named2.relay_id,), (p2.relay_id,)])
        for target, reason in (("#1@zz", "no project zz"),
                               (f"#9@{name}", f"no relay #9 in project {name}")):
            with self.subTest(target=target):
                error = self.refused("E-REF-UNRESOLVED", draft(to=to, refs=(target,)),
                                     sender=sender)
                self.assertEqual(error.params["reason"], reason)

    def review_with_finding(self, requester, reviewer, to):
        with tempfile.NamedTemporaryFile(delete=False) as handle:
            handle.write(b"FAILED\n")
        self.addCleanup(os.unlink, handle.name)
        request = self.submit(draft(kind="REVIEW", needs="review", to=reviewer.address),
                              sender=requester)
        return self.submit(draft(kind="REVIEW", verdict="must-revise",
                                 parent="#%d" % request.handle, to=to,
                                 refs=("file:" + os.path.realpath(handle.name),),
                                 findings=("blocking 1 x",)), sender=reviewer)

    def test_finding_handles_per_project(self):  # M20, M21
        self.review_with_finding(FOREIGN, FOREIGN, "v3-engine.planner")  # q's F1 comes first
        review = self.review_with_finding(PLANNER, IMPL, "v3-engine.planner")
        self.assertEqual(self.conn.execute("SELECT project_id, handle FROM findings ORDER BY rowid")
                         .fetchall(), [(PROJECT_Q, 1), (PROJECT, 1)])
        self.submit(draft(parent="#%d" % review.handle, resolves=("F1 withdrawn moot",)),
                    sender=IMPL)
        self.assertEqual(sorted(self.conn.execute("SELECT project_id, status FROM findings")),
                         [(PROJECT, "withdrawn"), (PROJECT_Q, "open")])


def _hammer(path, address, count, barrier, queue):
    """One submitter process; only a named busy answer resends the same draft."""
    conn = submit.open_store(path)
    seen, resends = [], 0
    try:
        barrier.wait(60)
        for iteration in range(count):
            ctx = submit.SubmitContext(
                SEATS[address], None, lambda: 1_700_000_000_000, FakeDirectory(),
                submission_key="hammer:%s:%d" % (address, iteration))
            data, retried = draft(), 0
            while True:
                try:
                    submit.submit(conn, ctx, data)
                    break
                except errors.EngineError as error:
                    if error.code == "E-STORE-BUSY":
                        if retried < 5:
                            retried += 1
                            resends += 1
                            continue
                        seen.append("E-STORE-BUSY after 5 resends")
                    else:
                        seen.append("%s: %s" % (type(error).__name__, error))
                    break
                except Exception as error:  # every other failure is counted, not resent
                    seen.append("%s: %s" % (type(error).__name__, error))
                    break
    finally:
        conn.close()
        queue.put((address, seen, resends))


def _resend_report(results: dict[str, tuple[list[str], int]]) -> str:
    return ("two-process admission resends: v3-engine.planner=%d v3-engine.implementer=%d"
            % (results["v3-engine.planner"][1], results["v3-engine.implementer"][1]))


class TestConcurrency(Store):  # PR-3 fold S2, S3
    def test_busy_store_answers_store_busy(self):
        # Breaks: a busy admission BEGIN escapes raw or leaves state behind.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "store"
            holder = submit.open_store(path)
            self.addCleanup(holder.close)
            platform_rows(holder)
            self.assertEqual(holder.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            self.assertEqual(holder.execute("PRAGMA busy_timeout").fetchone(), (5000,))
            conn = sqlite3.connect(path, timeout=0.05)
            self.addCleanup(conn.close)
            conn.execute("PRAGMA foreign_keys=ON")
            ctx, data = self.ctx(submission_key="busy-admission"), draft()
            holder.execute("BEGIN IMMEDIATE")
            try:
                outcome = submit.submit(conn, ctx, data)
            except Exception as error:
                outcome = error
            finally:
                holder.rollback()
            self.assertEqual(getattr(outcome, "code", None), "E-STORE-BUSY", repr(outcome))
            self.assertFalse(conn.in_transaction)
            self.assertEqual(conn.execute("SELECT count(*) FROM relays").fetchone(), (0,))
            self.assertEqual(conn.execute("SELECT count(*) FROM refusals").fetchone(), (0,))
            receipt = submit.submit(conn, ctx, data)
            self.assertIsInstance(receipt, submit.Admitted)
            self.assertEqual(submit.submit(conn, ctx, data), receipt)
            self.assertEqual(conn.execute("SELECT count(*) FROM relays").fetchone(), (1,))

    def test_busy_refusal_row_answers_store_busy(self):
        # Breaks: refusal BEGIN returns the header code or a raw busy fault.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "store"
            holder = submit.open_store(path)
            self.addCleanup(holder.close)
            platform_rows(holder)
            self.assertEqual(holder.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            conn = sqlite3.connect(path, timeout=0.05)
            self.addCleanup(conn.close)
            conn.execute("PRAGMA foreign_keys=ON")
            ctx, data = self.ctx(submission_key="busy-refusal"), b"invalid\n"
            holder.execute("BEGIN IMMEDIATE")
            try:
                outcome = submit.submit(conn, ctx, data)
            except Exception as error:
                outcome = error
            finally:
                holder.rollback()
            self.assertEqual(getattr(outcome, "code", None), "E-STORE-BUSY", repr(outcome))
            self.assertFalse(conn.in_transaction)
            self.assertEqual(conn.execute("SELECT count(*) FROM refusals").fetchone(), (0,))
            with self.assertRaises(errors.EngineError) as caught:
                submit.submit(conn, ctx, data)
            self.assertEqual(caught.exception.code, "E-HEADER-GRAMMAR")
            self.assertEqual(conn.execute("SELECT count(*) FROM relays").fetchone(), (0,))
            self.assertEqual(conn.execute("SELECT count(*) FROM refusals").fetchone(), (1,))

    def test_busy_commit_answers_store_busy(self):
        # Breaks: admission or refusal COMMIT busy fails to roll back and type the answer.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "store"
            conn = submit.open_store(path)
            self.addCleanup(conn.close)
            platform_rows(conn)
            conn.execute("PRAGMA busy_timeout=50")
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            reader = sqlite3.connect(path)
            self.addCleanup(reader.close)
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM projects").fetchall()
            ctx, data = self.ctx(submission_key="busy-commit"), draft()
            refused = self.ctx(submission_key="busy-refusal-commit")
            try:
                try:
                    outcome = submit.submit(conn, ctx, data)
                except Exception as error:
                    outcome = error
                self.assertEqual(getattr(outcome, "code", None), "E-STORE-BUSY", repr(outcome))
                self.assertFalse(conn.in_transaction)
                self.assertEqual(conn.execute("SELECT count(*) FROM relays").fetchone(), (0,))
                try:
                    outcome = submit.submit(conn, refused, b"invalid\n")
                except Exception as error:
                    outcome = error
                self.assertEqual(getattr(outcome, "code", None), "E-STORE-BUSY", repr(outcome))
                self.assertFalse(conn.in_transaction)
                self.assertEqual(conn.execute("SELECT count(*) FROM refusals").fetchone(), (0,))
            finally:
                reader.rollback()
            receipt = submit.submit(conn, ctx, data)
            self.assertEqual(submit.submit(conn, ctx, data), receipt)
            with self.assertRaises(errors.EngineError) as caught:
                submit.submit(conn, refused, b"invalid\n")
            self.assertEqual(caught.exception.code, "E-HEADER-GRAMMAR")
            self.assertEqual(conn.execute("SELECT count(*) FROM relays").fetchone(), (1,))
            self.assertEqual(conn.execute("SELECT count(*) FROM refusals").fetchone(), (1,))

    def test_hammer_resends_busy_answers(self):
        # Breaks: lost/changed-key retries, wrong bound, retrying nonbusy, or wrong counts.
        import queue
        for case in ("admitted", "exhausted", "not-busy"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "store"
                conn = submit.open_store(path)
                self.addCleanup(conn.close)
                platform_rows(conn)
                calls = []
                real_submit = submit.submit
                def scripted(connection, ctx, data):
                    calls.append((ctx.submission_key, data))
                    if ctx.submission_key.endswith(":0"):
                        count = sum(key == ctx.submission_key for key, _ in calls)
                        if case == "not-busy":
                            raise errors.error_for("E-SUBMISSION-KEY-REUSED")
                        if case == "exhausted" or count == 1:
                            raise errors.error_for("E-STORE-BUSY")
                    return real_submit(connection, ctx, data)
                output = queue.Queue()
                with mock.patch.object(submit, "submit", scripted):
                    _hammer(path, "v3-engine.planner", 2, threading.Barrier(1), output)
                item = output.get_nowait()
                self.assertEqual(len(item), 3, item)
                address, seen, resends = item
                self.assertEqual(address, "v3-engine.planner")
                first = [(key, data) for key, data in calls if key != "hammer:v3-engine.planner:1"]
                second = [(key, data) for key, data in calls if key == "hammer:v3-engine.planner:1"]
                self.assertEqual(len(second), 1)
                self.assertTrue(all(value == first[0] for value in first))
                if case == "admitted":
                    self.assertEqual(len(first), 2)
                    self.assertEqual(seen, [])
                    self.assertEqual(resends, 1)
                    self.assertEqual(conn.execute("SELECT count(*) FROM relays WHERE submission_key=?",
                        ("hammer:v3-engine.planner:0",)).fetchone(), (1,))
                elif case == "exhausted":
                    self.assertEqual(len(first), 6)
                    self.assertEqual(seen, ["E-STORE-BUSY after 5 resends"])
                    self.assertEqual(resends, 5)
                else:
                    self.assertEqual(len(first), 1)
                    self.assertEqual(len(seen), 1)
                    self.assertIn("E-SUBMISSION-KEY-REUSED", seen[0])
                    self.assertEqual(resends, 0)
                self.assertEqual(conn.execute("SELECT count(*) FROM relays WHERE submission_key=?",
                    ("hammer:v3-engine.planner:1",)).fetchone(), (1,))

    def test_resend_report(self):
        # Breaks: dropping one worker's counts or varying their presentation order.
        self.assertTrue(callable(globals().get("_resend_report")))
        self.assertEqual(_resend_report({"v3-engine.implementer": (["x"], 2),
            "v3-engine.planner": ([], 0)}),
            "two-process admission resends: v3-engine.planner=0 v3-engine.implementer=2")

    def test_two_processes_admit_every_draft(self):  # S3, acceptance 9
        spawn = multiprocessing.get_context("spawn")
        with tempfile.TemporaryDirectory() as name:
            path = os.path.join(name, "store")
            seeded = submit.open_store(path)
            platform_rows(seeded)
            seeded.commit()
            # Production opens WAL. Durability pragmas are per connection;
            # synchronous=FULL and fullfsync lengthen commits, not lock contention.
            self.assertEqual(seeded.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            seeded.close()
            barrier, queue = spawn.Barrier(2), spawn.Queue()
            workers = [spawn.Process(target=_hammer, args=(path, address, 300, barrier, queue))
                       for address in ("v3-engine.planner", "v3-engine.implementer")]
            def cleanup_spawn():
                nonlocal barrier, queue
                active = [process for process in workers if process.pid is not None]
                for process in active:
                    if process.exitcode is None:
                        process.terminate()
                        process.join(5)
                    if process.exitcode is None:
                        process.kill()
                        process.join(5)
                survivors = [process.pid for process in active if process.exitcode is None]
                self.assertEqual(survivors, [], "spawn workers survived cleanup")
                # Drop the worker and semaphore owners before closing the
                # tracker's pipe. Its wait is unsafe with a live worker.
                queue.close()
                queue.join_thread()
                active.clear()
                workers.clear()
                barrier = queue = None
                tracker = resource_tracker._resource_tracker
                tracker._stop()
                self.assertIsNone(tracker._pid)

            self.addCleanup(cleanup_spawn)
            for worker in workers:
                worker.start()
            results = {address: (seen, resends) for address, seen, resends
                       in (queue.get(timeout=120) for _ in workers)}
            for worker in workers:
                worker.join(30)
            self.assertEqual([worker.exitcode for worker in workers], [0, 0])
            report = _resend_report(results)
            print(report, file=sys.stderr)
            self.assertEqual({address: value[0] for address, value in results.items()},
                             {"v3-engine.planner": [], "v3-engine.implementer": []}, report)
            conn = sqlite3.connect(path)
            try:
                rows = conn.execute("SELECT handle, id, created_at, sender_seat_id FROM relays"
                                    " ORDER BY handle").fetchall()
            finally:
                conn.close()
        self.assertEqual([row[0] for row in rows], list(range(1, 601)))
        self.assertEqual([row[1] for row in rows], sorted(row[1] for row in rows))
        self.assertTrue(all(b[2] > a[2] for a, b in zip(rows, rows[1:])))
        senders = [row[3] for row in rows]
        self.assertTrue(any(a != b for a, b in zip(senders, senders[1:])))  # they interleaved

    def test_reference_resolution_holds_no_write_lock(self):  # S2
        with tempfile.TemporaryDirectory() as name:
            path = os.path.join(name, "store")
            check = Path(os.path.realpath(name)) / "check.txt"
            check.write_bytes(b"ok\n")
            seeded = submit.open_store(path)
            platform_rows(seeded)
            seeded.commit()
            seeded.close()
            inside, release, result = threading.Event(), threading.Event(), {}
            read_file = refs.read_file

            def slow(target, keep):
                inside.set()
                release.wait(30)
                return read_file(target, keep)

            def first():
                conn = submit.open_store(path)
                try:
                    result["a"] = submit.submit(conn, self.ctx(), draft(refs=("file:" + str(check),)))
                except BaseException as error:
                    result["a"] = error
                finally:
                    conn.close()

            with mock.patch.object(refs, "read_file", slow):
                thread = threading.Thread(target=first)
                thread.start()
                try:
                    self.assertTrue(inside.wait(30))
                    conn = sqlite3.connect(path, timeout=0.5)  # a held write lock fails fast
                    conn.execute("PRAGMA foreign_keys = ON")
                    try:
                        second = submit.submit(conn, self.ctx(IMPL), draft())
                        with self.assertRaises(errors.EngineError) as caught:
                            submit.submit(conn, self.ctx(IMPL), b"KIND: SITREP\nROLE: x\n\nbody")
                        self.assertEqual(caught.exception.code, "E-HEADER-UNKNOWN-KEY")
                        self.assertEqual(conn.execute("SELECT count(*) FROM refusals").fetchone(),
                                         (1,))
                    finally:
                        conn.close()
                finally:
                    release.set()
                    thread.join(30)
        self.assertIsInstance(result["a"], submit.Admitted)
        self.assertEqual((second.handle, result["a"].handle), (1, 2))


def vm_steps(conn, call):
    """SQLite virtual-machine steps a call runs: work that grows with the rows
    a statement visits, and no wall clock (PR-3 fold S7, R14)."""
    count = [0]

    def tick():
        count[0] += 1
        return 0

    conn.set_progress_handler(tick, 1)
    try:
        call()
    finally:
        conn.set_progress_handler(None, 1)
    return count[0]


class TestSubmitCost(Store):  # PR-3 fold S7
    def seed(self, count):
        """count relays of project p from earlier seats, one finding per ten."""
        rows, last = [], None
        for n in range(1, count + 1):
            last = submit.new_uuid7(1_000 + n, last)
            rows.append((last, n, 1_000 + n))
        self.conn.executemany(
            "INSERT INTO relays (id, handle, project_id, kind, needs, subject, sender_seat_id,"
            " created_at, body_sha256, meta_sha256, body_bytes, header_bytes)"
            f" VALUES (?, ?, '{PROJECT}', 'SITREP', 'none', 's', '%s', ?, ?, ?, 0, 0)" % OTHER.seat_id,
            [(rid, n, at, "a" * 64, "a" * 64) for rid, n, at in rows])
        self.conn.executemany(
            "INSERT INTO findings (id, handle, project_id, raised_in, raiser_seat_id, severity,"
            f" summary, status) VALUES (?, ?, '{PROJECT}', ?, '%s', 'advisory', 's', 'withdrawn')" % OTHER.seat_id,
            [("f%07d" % n, n // 10 + 1, rid) for rid, n, _ in rows if n % 10 == 0])
        self.conn.commit()

    def steps(self, count):
        self.setUp()
        self.seed(count)
        check = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(lambda: __import__("shutil").rmtree(check))
        (check / "out.txt").write_bytes(b"FAILED\n")
        request = {}
        root = vm_steps(self.conn, lambda: request.setdefault("r", self.submit(draft(
            kind="REVIEW", needs="review", to="v3-engine.implementer"))))
        reply = vm_steps(self.conn, lambda: self.submit(draft(
            kind="REVIEW", verdict="must-revise", parent="#%d" % request["r"].handle,
            refs=("file:%s/out.txt" % check, "#%d" % (count // 2)),
            findings=("blocking 1 x",)), sender=IMPL))
        return {"root": root, "reply": reply}

    def test_submit_cost_flat(self):
        record = {count: self.steps(count) for count in (1_000, 50_000)}
        print("submit cost (SQLite VM steps):", record)
        for name in ("root", "reply"):
            small, large = record[1_000][name], record[50_000][name]
            self.assertLess(large, small * 1.5, record)


class TestContext(Store):  # PR-3 fold S6
    def test_git_state_validated(self):
        good = (GIT_STATE, None, submit.GitState(None, None, None, 0, "0" * 64),
                submit.GitState("repo-1", "b" * 64, None, 0, "f" * 64))
        for state in good:
            with self.subTest(state=state):
                submit.SubmitContext(PLANNER, state, self.now, self.directory,
                                         submission_key="git-state-fixture")
        bad = (submit.GitState("repo-1", "abc", "main", 2, "0" * 64),
               submit.GitState("repo-1", "A" * 40, "main", 2, "0" * 64),
               submit.GitState("repo-1", "a" * 40, "main", -1, "0" * 64),
               submit.GitState("repo-1", "a" * 40, "main", "2", "0" * 64),
               submit.GitState("repo-1", "a" * 40, "main", True, "0" * 64),
               submit.GitState("repo-1", "a" * 40, "main", 2, "F" * 64),
               submit.GitState("repo-1", "a" * 40, "main", 2, "0" * 63),
               submit.GitState("", "a" * 40, "main", 2, "0" * 64),
               submit.GitState("repo-1", "a" * 40, "", 2, "0" * 64),
               submit.GitState(None, "a" * 40, None, 0, "0" * 64),
               submit.GitState(None, None, "main", 0, "0" * 64),
               submit.GitState(None, None, None, 3, "0" * 64),
               ("repo-1", "a" * 40, "main", 2, "0" * 64))
        for state in bad:
            with self.subTest(state=state):
                with self.assertRaises(ValueError):
                    submit.SubmitContext(PLANNER, state, self.now, self.directory,
                                         submission_key="git-state-fixture")
        self.assertEqual(self.counts(), dict.fromkeys(TABLES, 0))


class TestActivity(Store):  # PR-3 fold R6
    def test_admission_is_activity(self):
        admitted = self.submit(draft())
        self.assertEqual(self.conn.execute("SELECT seat_id, last_request_at FROM seat_activity")
                         .fetchall(), [(PLANNER.seat_id, admitted.created_at_ms)])
        self.clock -= 10_000  # an earlier clock never moves activity back
        later = self.submit(draft())
        self.assertEqual(self.conn.execute("SELECT last_request_at FROM seat_activity")
                         .fetchone()[0], later.created_at_ms)
        with mock.patch.object(submit, "_write_answered_by", side_effect=RuntimeError("fault")):
            with self.assertRaises(RuntimeError):
                self.submit(draft(parent="#1"), sender=PLANNER)
        self.assertEqual(self.conn.execute("SELECT last_request_at FROM seat_activity")
                         .fetchone()[0], later.created_at_ms)  # it commits with the admission
        self.refused("E-PARENT-UNKNOWN", draft(parent="#99"), sender=IMPL, line=3)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM seat_activity").fetchone(), (1,))
        # a later activity, such as a read, is never moved back by an admission
        self.conn.execute("UPDATE seat_activity SET last_request_at = ?", (later.created_at_ms + 10**6,))
        self.conn.commit()
        self.submit(draft())
        self.assertEqual(self.conn.execute("SELECT last_request_at FROM seat_activity")
                         .fetchone()[0], later.created_at_ms + 10**6)


class TestDigest(Store):
    def test_metadata_digest_converges(self):  # erratum E1
        tight = self.submit(draft(to="v3-engine.planner,v3-engine.implementer"))
        spaced = self.submit(draft(to="v3-engine.planner, v3-engine.implementer"))
        other = self.submit(draft(to="v3-engine.planner, v3-other.planner"))
        copied = self.submit(draft(to="v3-engine.planner,v3-engine.implementer",
                                   cc="v3.orchestrator-planner"))
        def digest(a):
            return self.relay(a.relay_id)["meta_sha256"]

        self.assertEqual(digest(tight), digest(spaced))
        self.assertNotEqual(digest(tight), digest(other))
        self.assertNotEqual(digest(tight), digest(copied))  # CC is a field of the digest
        self.assertRegex(digest(tight), r"\A[0-9a-f]{64}\Z")

    def test_digest_over_resolved_targets(self):
        clean_git_environment(self)  # PR-3 fold S10, DD § 5
        root = self.submit(draft())
        def digest(a):
            return self.relay(a.relay_id)["meta_sha256"]

        by_handle = self.submit(draft(parent="#1", refs=("#1",)))
        by_id = self.submit(draft(parent=root.relay_id, refs=("#1@p",)))
        self.assertEqual(digest(by_handle), digest(by_id))
        other = self.submit(draft(parent="#1", refs=("#2",)))
        self.assertNotEqual(digest(by_handle), digest(other))
        with tempfile.TemporaryDirectory() as name:
            home = Path(os.path.realpath(name))
            (home / "n.txt").write_bytes(b"n\n")
            with mock.patch.object(submit, "_home", return_value=str(home)):
                tilde = self.submit(draft(refs=("file:~/n.txt",)))
                plain = self.submit(draft(refs=("file:" + str(home / "n.txt"),)))
        self.assertEqual(digest(tilde), digest(plain))
        repo = Repo({"src/a.py": "one\ntwo\n"})
        self.addCleanup(repo.close)
        self.directory.checkouts["bivpak"] = repo.path
        commit = git(repo.path, "rev-parse", "main")
        named = self.submit(draft(refs=("bivpak@main:src/a.py#L2",)))
        pinned = self.submit(draft(refs=("bivpak@%s:src/a.py#L2" % commit,)))
        self.assertEqual(digest(named), digest(pinned))
        wider = self.submit(draft(refs=("bivpak@main:src/a.py#L1-L2",)))
        self.assertNotEqual(digest(named), digest(wider))



class TestTableDirectory(Store):
    """Task 6: addresses resolve over platform's tables as the joint lock states."""

    def setUp(self):
        super().setUp()
        self.table = submit.TableDirectory(self.conn, PROJECT)

    def test_table_directory_resolves(self):
        self.assertEqual(self.table.resolve("v3-engine.implementer", PLANNER), IMPL)
        self.assertEqual(self.table.resolve("v3-engine.planner@q", PLANNER), FOREIGN)
        operator = self.table.resolve("operator", IMPL)
        self.assertEqual((operator.seat_id, operator.address, operator.role, operator.project_id),
                         (submit.OPERATOR_SEAT_ID, "operator", "operator", PROJECT))
        self.conn.execute("UPDATE team_instances SET closed_at = 5 WHERE id = 't2'")
        self.conn.execute("UPDATE seats SET state = 'stood-down' WHERE id = ?", (ORCH.seat_id,))
        for address, reason in (
                ("orchestrator", "not an address"), ("v3-engine.pair-planner", "unknown role word"),
                ("v3-engine.pair-implementer", "unknown role word"),
                ("v3-engine.reviewer", "no seat"), ("nope.planner", "no open team"),
                ("v3-other.planner", "no open team"), ("v3.orchestrator-planner", "stood down"),
                ("v3-engine.planner@zz", "no project"), ("operator@q", "operator qualified with @")):
            with self.subTest(address=address):
                with self.assertRaises(header.AddressRefused) as caught:
                    self.table.resolve(address, PLANNER)
                self.assertIn(reason, caught.exception.reason)

    # J2's reason words, one per platform reason; header.parse names them in E-ADDRESS.
    J2_REASONS = {
        addresses.Reason.NOT_AN_ADDRESS: "not an address: no .<role> part and not operator",
        addresses.Reason.AT_EMPTY_OR_REPEATED: "empty or repeated @",
        addresses.Reason.UPPERCASE: "uppercase",
        addresses.Reason.BAD_CHARACTER: "a character outside the grammar",
        addresses.Reason.UNKNOWN_ROLE: "unknown role word",
        addresses.Reason.NAME_TOO_LONG: "name too long",
        addresses.Reason.WHITESPACE_IN_TOKEN: "whitespace inside a token",
        addresses.Reason.OPERATOR_QUALIFIED: "operator qualified with @",
    }

    def test_validator_is_platform_s(self):
        """header.parse refuses what platform's validator refuses, on platform's fixture list
        (DD-v3-platform J1, J2): the default validator is platform's parse_address, and every
        refused token is E-ADDRESS with J2's reason, or a header refusal that comes first."""
        default = inspect.signature(header.parse).parameters["validate_address"].default
        self.assertIs(default, addresses.parse_address)
        self.assertEqual(set(self.J2_REASONS), set(addresses.Reason))
        self.assertEqual(set(REFUSALS), set(addresses.Reason))
        for token in ACCEPTED:
            with self.subTest(accepted=token):
                self.assertEqual(header.parse(draft(to=token)).to, (token,))
        # Tokens the header line refuses before any address is read: an empty value, and a
        # value with whitespace at its end (header grammar).
        before = {"": "E-HEADER-EMPTY", "x.planner\t": "E-HEADER-GRAMMAR"}
        for reason, tokens in REFUSALS.items():
            for token in tokens:
                with self.subTest(reason=reason, token=token):
                    with self.assertRaises(addresses.AddressRefused):
                        addresses.parse_address(token)
                    with self.assertRaises(errors.EngineError) as caught:
                        header.parse(draft(to=token))
                    if token in before:
                        self.assertEqual(caught.exception.code, before[token])
                        continue
                    self.assertEqual(caught.exception.code, "E-ADDRESS")
                    self.assertEqual(caught.exception.params["reason"], self.J2_REASONS[reason])
        self.assertEqual(set(before), {token for tokens in REFUSALS.values() for token in tokens
                                       if token in before})

    def test_header_keeps_no_address_grammar(self):
        """J1, J-T1: the parser calls the validator and keeps no grammar of its own."""
        for name in ("ROLE_WORDS", "_ALIASES", "syntactic_address", "_address_problem"):
            with self.subTest(name=name):
                self.assertFalse(hasattr(header, name))
        source = Path(header.__file__).read_text(encoding="utf-8")
        for word in ("pair-planner", "orchestrator-reviewer", "domain-planner"):
            with self.subTest(word=word):
                self.assertNotIn(word, source)

    def test_alias_names_canonical_word(self):
        with self.assertRaises(header.AddressRefused) as caught:
            self.table.resolve("v3-engine.pair-planner", PLANNER)
        self.assertEqual(caught.exception.canonical, "planner")

    def test_reopened_team_resolves_to_new_instance(self):
        self.conn.execute("UPDATE team_instances SET closed_at = 5 WHERE id = 't2'")
        self.conn.execute("INSERT INTO team_instances (id, project_id, name, level, opened_at,"
                          f" opened_by) VALUES ('t2b', '{PROJECT}', 'v3-other', 'pair', 6, 'operator')")
        self.conn.execute("INSERT INTO seats (id, team_instance_id, role, state) VALUES"
                          " ('seat-new', 't2b', 'planner', 'vacant')")
        seat = self.table.resolve("v3-other.planner", PLANNER)
        self.assertEqual((seat.seat_id, seat.team_instance_id), ("seat-new", "t2b"))

    def test_checkout(self):
        self.assertIsNone(self.table.checkout("bivpak"))
        self.conn.executemany("INSERT INTO repository_checkouts (repository_id, path,"
                              " last_seen_at, checkout_id, route_created_at) VALUES ('repo-1', ?, ?, 'table-checkout', 1)",
                              [("/w/old", 1), ("/w/new", 9)])
        self.assertEqual(self.table.checkout("bivpak"), Path("/w/new"))
        self.conn.execute("UPDATE repository_checkouts SET ended_at = 10 WHERE path = '/w/new'")
        self.assertEqual(self.table.checkout("bivpak"), Path("/w/old"))
        self.conn.execute("UPDATE repository_checkouts SET ended_at = 11 WHERE path = '/w/old'")
        self.assertIsNone(self.table.checkout("bivpak"))
        self.assertIsNone(self.table.checkout("nope"))
        self.assertTrue(self.table.has_repository("bivpak"))
        self.assertFalse(self.table.has_repository("nope"))
        self.assertIsNone(submit.TableDirectory(self.conn, PROJECT_Q).checkout("bivpak"))

    def test_submit_through_tables(self):
        admitted = submit.submit(self.conn, submit.SubmitContext(
            PLANNER, GIT_STATE, self.now, self.table, submission_key="table-directory"),
            draft(to="v3-engine.implementer", cc="operator"))
        rows = self.conn.execute("SELECT seat_id, special, role FROM recipients WHERE relay_id = ?"
                                 " ORDER BY role DESC", (admitted.relay_id,)).fetchall()
        self.assertEqual(rows, [(IMPL.seat_id, None, "to"), (None, "operator", "cc")])


class TestParties(Store):
    """Planner Q1: a party is a seat or a special, written to its exclusive arc."""

    def test_operator_answer_admission(self):
        # Breaks: operator answers fail admission, fail to end exemption, or lose replay.
        from relay_engine import queries
        operator=SEATS['operator']
        work=self.submit(draft(to=PLANNER.address,needs='act'),sender=IMPL)
        q=self.submit(draft(kind='QUESTION',to='operator',needs='answer'))
        now=self.clock+24*60*60_000
        self.assertEqual([f for f in queries.unopened_flags(self.conn,PROJECT,now)
                          if f.seat_id==PLANNER.seat_id],[])
        data=draft(parent='#%d'%q.handle,to=PLANNER.address,kind='SITREP',needs='none')
        receipt=self.submit(data,sender=operator,submission_key='operator-answer')
        self.assertEqual(self.conn.execute("SELECT answered_by FROM recipients WHERE relay_id=?"
                                           " AND special='operator'",(q.relay_id,)).fetchone(),
                         (receipt.relay_id,))
        self.assertIn(work.relay_id,{f.relay_id for f in queries.unopened_flags(self.conn,PROJECT,now)})
        self.assertEqual(self.submit(data,sender=operator,submission_key='operator-answer'),receipt)
        with self.assertRaises(errors.EngineError) as caught:
            self.submit(data+b'other',sender=operator,submission_key='operator-answer')
        self.assertEqual(caught.exception.code,'E-SUBMISSION-KEY-REUSED')
        self.assertIsNone(self.conn.execute("SELECT 1 FROM seat_activity WHERE seat_id='operator'").fetchone())

    def test_operator_and_system_as_parties(self):
        question = self.submit(draft(kind="QUESTION", to="operator", needs="answer"), sender=IMPL)
        answer = self.submit(draft(parent="#%d" % question.handle, to="v3-engine.implementer"),
                             sender=SEATS["operator"])
        self.assertEqual(self.conn.execute(
            "SELECT seat_id, special, answered_by FROM recipients WHERE relay_id = ?",
            (question.relay_id,)).fetchall(), [(None, "operator", answer.relay_id)])
        self.assertEqual(self.conn.execute(
            "SELECT sender_seat_id, sender_special FROM relays WHERE id = ?",
            (answer.relay_id,)).fetchone(), (None, "operator"))
        self.assertEqual(self.conn.execute(
            "SELECT opened_by_seat_id, opened_by_special FROM bundles").fetchall(),
            [(IMPL.seat_id, None)])
        self.refused("E-PARENT-UNKNOWN", draft(parent="#9"), sender=SEATS["operator"])
        self.assertEqual(self.conn.execute(
            "SELECT seat_id, special FROM refusals").fetchall(), [(None, "operator")])
        self.assertEqual(submit.party_columns("system"), (None, "system"))
        from relay_engine import queries
        queries.read(self.conn, question.relay_id, "operator", 77)  # the operator reads
        self.assertEqual(self.conn.execute(
            "SELECT opened_at FROM recipients WHERE relay_id = ?", (question.relay_id,)).fetchone(),
            (77,))
        self.assertEqual(self.conn.execute("SELECT seat_id FROM seat_activity").fetchall(),
                         [(IMPL.seat_id,)])  # the QUESTION's admission (PR-3 R6); none for the operator
        self.assertEqual(submit.party_columns(IMPL.seat_id), (IMPL.seat_id, None))

    def test_unknown_repository_refused(self):
        self.directory.checkouts["nope"] = "/x"
        error = self.refused("E-REF-UNRESOLVED", draft(refs=("nope@main:a.py",)), line=6)
        self.assertIn("not known to this project", error.cause)

    def test_known_repository_without_open_checkout_refused(self):
        error = self.refused("E-REF-UNRESOLVED", draft(refs=("bivpak@main:a.py",)), line=6)
        self.assertIn("repository bivpak has no registered checkout in this project", error.cause)
        self.assertNotIn("not known to this project", error.cause)


class TestAdmissionReplay(Store):
    """Breaks: lost receipt, party collisions, poisoned keys and missed lock recheck."""

    def require_replay(self):
        self.assertIn("submission_key", submit.SubmitContext.__dataclass_fields__,
                      "external admission requires the reviewed submission_key field")

    def full_state(self, conn=None):
        conn = self.conn if conn is None else conn
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        return {table: sorted(conn.execute('SELECT * FROM "' + table + '"').fetchall(),
                              key=repr) for table in tables}

    def test_replay_returns_exact_receipt(self):
        self.require_replay()
        data = draft(subject="original")
        first = self.submit(data, submission_key="retry")
        state = self.full_state()
        self.clock += 500
        self.assertEqual(self.submit(data, submission_key="retry"), first)
        self.assertEqual(self.full_state(), state)
        for changed in (draft(subject="changed"), b"not a valid header\n"):
            before = self.full_state()
            with self.assertRaises(errors.EngineError) as caught:
                self.submit(changed, submission_key="retry")
            self.assertEqual(caught.exception.code, "E-SUBMISSION-KEY-REUSED")
            after = self.full_state()
            self.assertEqual(len(after.pop("refusals")), len(before.pop("refusals")) + 1)
            self.assertEqual(after, before)
            self.assertEqual(self.conn.execute(
                "SELECT code, draft_sha256 FROM refusals ORDER BY id DESC LIMIT 1"
            ).fetchone(), ("E-SUBMISSION-KEY-REUSED", hashlib.sha256(changed).hexdigest()))

    def test_replay_party_uniqueness(self):
        self.require_replay()
        data = draft(to="operator")
        receipts = []
        for party in (PLANNER, IMPL, SEATS["operator"]):
            first = self.submit(data, sender=party, submission_key="shared")
            state = self.full_state()
            self.assertEqual(self.submit(data, sender=party, submission_key="shared"), first)
            self.assertEqual(self.full_state(), state)
            receipts.append(first.relay_id)
        self.assertEqual(len(set(receipts)), 3)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM relays").fetchone(), (3,))
        self.assertEqual(self.conn.execute(
            "SELECT sender_seat_id, sender_special FROM relays WHERE id=?",
            (receipts[-1],)).fetchone(), (None, "operator"))

    def test_replay_refusal_does_not_reserve_key(self):
        self.require_replay()
        bad = draft(parent="#999")
        with self.assertRaises(errors.EngineError) as caught:
            self.submit(bad, submission_key="correctable")
        self.assertEqual(caught.exception.code, "E-PARENT-UNKNOWN")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM relays").fetchone(), (0,))
        good = self.submit(draft(), submission_key="correctable")
        self.assertEqual(good.handle, 1)
        self.assertEqual(self.conn.execute("SELECT code, draft_sha256 FROM refusals").fetchall(),
                         [("E-PARENT-UNKNOWN", hashlib.sha256(bad).hexdigest())])
        state = self.full_state()
        self.assertEqual(self.submit(draft(), submission_key="correctable"), good)
        self.assertEqual(self.full_state(), state)

    def test_replay_serialized_connections(self):
        self.require_replay()

        class SchedulingConnection(sqlite3.Connection):
            before_begin = None

            def execute(connection, sql, parameters=()):
                callback = connection.before_begin
                if sql == "BEGIN IMMEDIATE" and callback is not None:
                    connection.before_begin = None
                    callback()
                return super().execute(sql, parameters)

        for conflict in (False, True):
            with self.subTest(conflict=conflict), tempfile.TemporaryDirectory() as name:
                path = str(Path(name) / "replay.sqlite")
                first = sqlite3.connect(path, factory=SchedulingConnection)
                second = None
                try:
                    first.execute("PRAGMA foreign_keys = ON")
                    self.assertEqual(first.execute("PRAGMA journal_mode=WAL").fetchone(),
                                     ("wal",))
                    schema.init_v3(first)
                    platform_rows(first)
                    second = submit.open_store(path)
                    data = draft(subject="winner")
                    incoming = draft(subject="loser") if conflict else data
                    winner = []
                    second_ctx = self.ctx(submission_key="race", git_state=None)
                    first_ctx = self.ctx(submission_key="race", git_state=None)
                    first.before_begin = lambda: winner.append(
                        submit.submit(second, second_ctx, data))
                    if conflict:
                        with self.assertRaises(errors.EngineError) as caught:
                            submit.submit(first, first_ctx, incoming)
                        self.assertEqual(caught.exception.code, "E-SUBMISSION-KEY-REUSED")
                    else:
                        receipt = submit.submit(first, first_ctx, incoming)
                        self.assertEqual(receipt, winner[0])
                    self.assertEqual(len(winner), 1)
                    self.assertEqual(first.execute("SELECT count(*) FROM relays").fetchone(), (1,))
                    self.assertEqual(first.execute("SELECT count(*) FROM bodies").fetchone(), (1,))
                    self.assertEqual(first.execute("SELECT count(*) FROM refusals").fetchone(),
                                     (int(conflict),))
                    state = self.full_state(first)
                    self.assertEqual(submit.submit(first, first_ctx, data), winner[0])
                    self.assertEqual(self.full_state(first), state)
                    self.assertFalse(first.in_transaction)
                    self.assertFalse(second.in_transaction)
                finally:
                    if second is not None:
                        second.close()
                    first.close()

    def test_key_shape_and_digest(self):
        self.require_replay()
        with self.assertRaises(TypeError):
            submit.SubmitContext(PLANNER, GIT_STATE, self.now, self.directory)
        for invalid in (None, "", False, 1, b"key", [], {}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                submit.SubmitContext(PLANNER, GIT_STATE, self.now, self.directory,
                                     submission_key=invalid)
        self.assertEqual(self.full_state()["relays"], [])
        data = draft(cc="operator", body="exact original bytes\n")
        receipt = self.submit(data, submission_key="digest")
        self.assertEqual(self.conn.execute(
            "SELECT submission_key, draft_sha256 FROM relays WHERE id=?",
            (receipt.relay_id,)).fetchone(),
            ("digest", hashlib.sha256(data).hexdigest()))

    def test_sql_fixture_does_not_normalize_environment(self):
        # The real fixture must succeed while normalization/mutation fail closed.
        with mock.patch(__name__ + ".clean_git_environment",
                        side_effect=AssertionError("fixture normalized environment")), \
                mock.patch.object(os, "putenv", side_effect=AssertionError("putenv")), \
                mock.patch.object(os, "unsetenv", side_effect=AssertionError("unsetenv")):
            fixture = Store("runTest")
            try:
                fixture.setUp()
                self.assertEqual(fixture.conn.execute("PRAGMA foreign_keys").fetchone(), (1,))
                self.assertEqual(fixture.conn.execute("SELECT count(*) FROM projects").fetchone(),
                                 (2,))
                self.assertEqual(fixture.conn.execute(
                    "SELECT count(*) FROM schema_version").fetchone(), (1,))
                self.assertEqual(fixture.conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            finally:
                fixture.doCleanups()
        self.assertNotIn("clean_git_environment(", inspect.getsource(Store.setUp))

    def test_fixture_keys_distinguish_new_and_retry(self):
        self.require_replay()
        a, b = self.ctx(), self.ctx()
        self.assertTrue(a.submission_key)
        self.assertTrue(b.submission_key)
        self.assertNotEqual(a.submission_key, b.submission_key)
        first = submit.submit(self.conn, a, draft())
        second = submit.submit(self.conn, b, draft())
        self.assertNotEqual(first.relay_id, second.relay_id)
        explicit = self.ctx(submission_key="intentional-retry")
        receipt = submit.submit(self.conn, explicit, draft())
        state = self.full_state()
        self.assertEqual(submit.submit(
            self.conn, self.ctx(submission_key="intentional-retry"), draft()), receipt)
        self.assertEqual(self.full_state(), state)
        with self.assertRaises(ValueError):
            submit.SubmitContext(PLANNER, None, self.now, self.directory, submission_key="")



class TestLocalGuard(Store):
    def setUp(self):
        super().setUp()
        self.conn.execute("CREATE TEMP TABLE guard_probe (n INTEGER)")

    @staticmethod
    def deny_insert(action, table, column, database, trigger):
        if action == sqlite3.SQLITE_INSERT and table == "guard_probe":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def test_local_guard_restores_previous_layer_on_raise(self):
        self.assertTrue(hasattr(submit, "local_guarded"), "local guard adapter is missing")
        guarded = submit.local_guarded(self.conn)
        with guarded.guard(self.deny_insert):
            with self.assertRaisesRegex(RuntimeError, "inner block"):
                with guarded.guard(None):
                    raise RuntimeError("inner block")
            with self.assertRaises(sqlite3.DatabaseError):
                self.conn.execute("INSERT INTO guard_probe VALUES (1)")
        self.conn.execute("INSERT INTO guard_probe VALUES (2)")
        self.assertEqual(self.conn.execute("SELECT n FROM guard_probe").fetchall(), [(2,)])

    def test_local_guard_progress_restored(self):
        self.assertTrue(hasattr(submit, "local_guarded"), "local guard adapter is missing")
        guarded = submit.local_guarded(self.conn)
        calls = []
        def progress():
            calls.append(True)
            return 0

        with self.assertRaisesRegex(RuntimeError, "progress block"):
            with guarded.guard(None, progress=progress):
                self.assertEqual(guarded.execute("SELECT 1").fetchone(), (1,))
                raise RuntimeError("progress block")
        self.assertTrue(calls)
        calls.clear()
        self.assertEqual(self.conn.execute("SELECT 1").fetchone(), (1,))
        self.assertEqual(calls, [])

    def test_inner_none_guard_lifts_outer(self):
        self.assertTrue(hasattr(submit, "local_guarded"), "local guard adapter is missing")
        guarded = submit.local_guarded(self.conn)
        write = "INSERT INTO guard_probe VALUES (1)"
        with guarded.guard(self.deny_insert):
            with self.assertRaises(sqlite3.DatabaseError):
                self.conn.execute(write)
            with guarded.guard(None):
                guarded.execute(write)
            with self.assertRaises(sqlite3.DatabaseError):
                self.conn.execute(write)
        self.assertEqual(self.conn.execute("SELECT n FROM guard_probe").fetchall(), [(1,)])


class TestAdmissionHook(Store):
    """Breaks: post-commit callbacks, cached authority, partial writes and unsafe errors."""

    def require_hook(self):
        self.assertIn("after_admit", submit.SubmitContext.__dataclass_fields__,
                      "atomic admission requires the reviewed pre-commit hook")

    def hook_ctx(self, hook, writes=frozenset(), **kwargs):
        return replace(self.ctx(**kwargs), after_admit=hook, after_admit_writes=writes)

    def canaries(self):
        self.conn.executescript(
            "CREATE TABLE fixture_owned (id TEXT PRIMARY KEY, relay_id TEXT REFERENCES relays(id));"
            "CREATE TABLE fixture_other (id TEXT PRIMARY KEY);")
        patch = mock.patch.dict(schema.TABLE_OWNERS, {"fixture_owned": "authority"})
        patch.start()
        self.addCleanup(patch.stop)

    def assert_free(self):
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone(), (1,))
        self.conn.execute("CREATE TEMP TABLE IF NOT EXISTS fixture_cleanup (n INTEGER)")
        self.conn.execute("BEGIN")
        self.conn.execute("ROLLBACK")

    def reject_hook(self, hook, code="E-ADMISSION-HOOK"):
        before = self.counts()
        owned = self.conn.execute("SELECT * FROM fixture_owned ORDER BY id").fetchall()
        other = self.conn.execute("SELECT * FROM fixture_other ORDER BY id").fetchall()
        activity = self.conn.execute("SELECT * FROM seat_activity ORDER BY seat_id").fetchall()
        with self.assertRaises(errors.EngineError) as caught:
            submit.submit(self.conn, self.hook_ctx(hook, frozenset({"fixture_owned"})), draft())
        self.assertEqual(caught.exception.code, code)
        after = self.counts()
        self.assertEqual(after.pop("refusals"), before.pop("refusals") + 1)
        self.assertEqual(after, before)
        self.assertEqual(self.conn.execute("SELECT * FROM fixture_owned ORDER BY id").fetchall(), owned)
        self.assertEqual(self.conn.execute("SELECT * FROM fixture_other ORDER BY id").fetchall(), other)
        self.assertEqual(self.conn.execute("SELECT * FROM seat_activity ORDER BY seat_id").fetchall(), activity)
        self.assert_free()
        return caught.exception

    def test_hook_timing_and_same_transaction(self):
        self.require_hook()
        request = self.submit(draft(kind="REVIEW", needs="review", to=IMPL.address))
        seen = []
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "check.txt"
            path.write_bytes(b"real check\n")
            def hook(conn, admitted, parsed, ctx):
                self.assertIs(conn, self.conn)
                self.assertTrue(conn.in_transaction)
                self.assertEqual(conn.execute("SELECT subject FROM relays WHERE id=?",
                                             (admitted.relay_id,)).fetchone(), ("checked",))
                self.assertEqual(conn.execute("SELECT raised_in FROM findings").fetchall(),
                                 [(admitted.relay_id,)])
                self.assertEqual(conn.execute("SELECT answered_by FROM recipients WHERE relay_id=?",
                                             (request.relay_id,)).fetchone(), (admitted.relay_id,))
                self.assertEqual(conn.execute("SELECT last_request_at FROM seat_activity WHERE seat_id=?",
                                             (IMPL.seat_id,)).fetchone(), (admitted.created_at_ms,))
                self.assertEqual(parsed.subject, "checked")
                seen.append(admitted)
            ctx = self.hook_ctx(hook, sender=IMPL, submission_key="hook-retry")
            data = draft(kind="REVIEW", to=PLANNER.address, parent="#%d" % request.handle,
                         verdict="must-revise", subject="checked", refs=("file:" + str(path),),
                         findings=("blocking 1 actual check",))
            got = submit.submit(self.conn, ctx, data)
            self.assertEqual(seen, [got])
            self.assertEqual(submit.submit(self.conn, ctx, data), got)
            with self.assertRaises(errors.EngineError):
                submit.submit(self.conn, replace(ctx, submission_key="bad"), b"bad")
            self.assertEqual(seen, [got])
        self.assert_free()

    def test_hook_declared_owned_fk_atomic(self):
        self.require_hook()
        self.canaries()
        def good(conn, admitted, parsed, ctx):
            conn.execute("INSERT INTO fixture_owned VALUES (?,?)", ("positive", admitted.relay_id))
        admitted = submit.submit(self.conn, self.hook_ctx(good, frozenset({"fixture_owned"})), draft())
        self.assertEqual(self.conn.execute("SELECT * FROM fixture_owned").fetchall(),
                         [("positive", admitted.relay_id)])
        self.assert_free()
        def bad(conn, admitted, parsed, ctx):
            conn.execute("INSERT INTO fixture_owned VALUES (?,?)", ("negative", admitted.relay_id))
            raise RuntimeError("must not survive")
        self.reject_hook(bad)

    def test_hook_engineerror_refusal(self):
        self.require_hook()
        self.canaries()
        original = errors.error_for("E-SUBMISSION-KEY-REUSED")
        def typed(conn, admitted, parsed, ctx):
            conn.execute("INSERT INTO fixture_owned VALUES (?,?)", ("typed", admitted.relay_id))
            submit.file_system_relay(conn, ctx, draft(bundle="system"))
            raise original
        self.assertIs(self.reject_hook(typed, original.code), original)
        def plain(conn, admitted, parsed, ctx):
            conn.execute("INSERT INTO fixture_owned VALUES (?,?)", ("plain", admitted.relay_id))
            submit.file_system_relay(conn, ctx, draft(bundle="system"))
            raise RuntimeError("PRIVATE-MESSAGE-MUST-NOT-ESCAPE")
        error = self.reject_hook(plain)
        self.assertEqual(error.params["kind"], "RuntimeError")
        self.assertNotIn("PRIVATE-MESSAGE", repr(error.as_dict()) + repr(error.params))
        self.assertEqual(self.conn.execute("SELECT code FROM refusals ORDER BY id").fetchall(),
                         [(original.code,), ("E-ADMISSION-HOOK",)])

    def test_hook_warm_transaction_escapes(self):
        self.require_hook()
        self.canaries()
        self.conn.executescript(
            "BEGIN; COMMIT; BEGIN; ROLLBACK; begin; commit; SAVEPOINT warmed; RELEASE warmed;")
        self.conn.execute("ATTACH ':memory:' AS warmed")
        self.conn.execute("DETACH warmed")
        self.conn.execute("PRAGMA user_version")
        self.conn.execute("CREATE TABLE fixture_ddl (n INTEGER)")
        self.conn.execute("DROP TABLE fixture_ddl")
        def commit_begin(c, ctx):
            c.commit()
            c.execute("BEGIN")
        def rollback(c, ctx):
            c.rollback()
        def savepoint(c, ctx):
            c.execute("SAVEPOINT warmed")
            c.execute("RELEASE warmed")
        operations = [
            ("COMMIT", lambda c, x: c.execute("COMMIT")),
            ("COMMIT; BEGIN", lambda c, x: c.executescript("COMMIT; BEGIN")),
            ("conn.commit();BEGIN", commit_begin),
            ("ROLLBACK;BEGIN", lambda c, x: c.executescript("ROLLBACK; BEGIN")),
            ("lowercase", lambda c, x: c.executescript("commit; begin")),
            ("conn.rollback", rollback),
            ("SAVEPOINT/RELEASE", savepoint),
            ("ATTACH", lambda c, x: c.execute("ATTACH ':memory:' AS warmed")),
            ("DETACH", lambda c, x: c.execute("DETACH warmed")),
            ("PRAGMA", lambda c, x: c.execute("PRAGMA user_version")),
            ("DDL", lambda c, x: c.execute("CREATE TABLE fixture_ddl (n INTEGER)")),
            ("nested", lambda c, x: submit.submit(c, x, draft(subject="nested"))),
        ]
        for number, (label, operation) in enumerate(operations):
            with self.subTest(escape=label):
                def hook(conn, admitted, parsed, ctx):
                    conn.execute("INSERT INTO fixture_owned VALUES (?,?)", ("escape-%d" % number, admitted.relay_id))
                    operation(conn, ctx)
                try:
                    outcome = self.reject_hook(hook)
                except BaseException as error:
                    outcome = error
                self.assertIsInstance(outcome, errors.EngineError)

    def test_hook_write_set_trigger_cascade(self):
        self.require_hook()
        self.canaries()
        existing = self.submit(draft(subject="original"))
        self.conn.executescript(
            "CREATE TABLE fixture_parent (id TEXT PRIMARY KEY);"
            "CREATE TABLE fixture_child (id TEXT PRIMARY KEY, parent TEXT REFERENCES"
            " fixture_parent(id) ON DELETE CASCADE);"
            "INSERT INTO fixture_parent VALUES ('p'); INSERT INTO fixture_child VALUES ('c','p');")
        with mock.patch.dict(schema.TABLE_OWNERS, {"fixture_parent": "authority"}):
            operations = [
                lambda c, a: c.execute("UPDATE relays SET subject='forged'"),
                lambda c, a: c.execute("DELETE FROM relays"),
                lambda c, a: c.execute("INSERT INTO fixture_other VALUES ('forged')"),
                lambda c, a: c.execute("DELETE FROM fixture_parent WHERE id='p'"),
            ]
            for operation in operations:
                with self.subTest(operation=operations.index(operation)):
                    def hook(c, a, d, x):
                        operation(c, a)
                    before = self.counts()
                    with self.assertRaises(errors.EngineError) as caught:
                        submit.submit(self.conn, self.hook_ctx(
                            hook, frozenset({"fixture_owned", "fixture_parent"})), draft())
                    self.assertEqual(caught.exception.code, "E-ADMISSION-HOOK")
                    self.assertEqual(caught.exception.params["kind"], "DatabaseError")
                    after = self.counts()
                    self.assertEqual(after.pop("refusals"), before.pop("refusals") + 1)
                    self.assertEqual(after, before)
                    self.assertEqual(self.relay(existing.relay_id)["subject"], "original")
                    self.assertEqual(self.conn.execute("SELECT * FROM fixture_child").fetchall(), [("c", "p")])
                    self.assert_free()
        for target_sql in ("UPDATE relays SET subject='triggered'",
                           "INSERT INTO fixture_other VALUES ('triggered')"):
            with self.subTest(trigger=target_sql):
                self.conn.execute("CREATE TRIGGER fixture_trigger AFTER INSERT ON fixture_owned"
                                  " BEGIN " + target_sql + "; END")
                def hook(c, a, d, x):
                    c.execute("INSERT INTO fixture_owned VALUES (?,?)", ("trigger", a.relay_id))
                self.assertEqual(self.reject_hook(hook).params["kind"], "DatabaseError")
                self.conn.execute("DROP TRIGGER fixture_trigger")
        def direct(c, a, d, x):
            c.execute("INSERT INTO fixture_owned VALUES (?,?)", ("direct", a.relay_id))
        submit.submit(self.conn, self.hook_ctx(direct, frozenset({"fixture_owned"})), draft())
        self.assertEqual(self.conn.execute("SELECT count(*) FROM fixture_owned").fetchone(), (1,))
        self.assert_free()

    def test_system_filing_lift_keeps_hook_progress(self):
        class ProgressConnection(sqlite3.Connection):
            in_system_filing = False
            ticks_inside_filing = 0

            def set_progress_handler(conn, handler, steps):
                def tick():
                    conn.ticks_inside_filing += int(conn.in_system_filing)
                    return handler()
                return super().set_progress_handler(None if handler is None else tick, steps)

        self.conn = sqlite3.connect(":memory:", factory=ProgressConnection)
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA foreign_keys=ON")
        schema.init_v3(self.conn)
        platform_rows(self.conn)
        self.conn.execute("CREATE TEMP TABLE guard_probe (n INTEGER)")
        filed = []

        def hook(c, a, d, x):
            c.in_system_filing = True
            try:
                filed.append(submit.file_system_relay(c, x, draft(bundle="system")))
            finally:
                c.in_system_filing = False
            with self.assertRaises(sqlite3.DatabaseError):
                c.execute("INSERT INTO guard_probe VALUES (1)")

        submit.submit(self.conn, self.hook_ctx(hook), draft())
        self.assertEqual(len(filed), 1)
        self.assertEqual(self.relay(filed[0].relay_id)["sender_special"], "system")
        self.assertGreater(self.conn.ticks_inside_filing, 0)
        self.assertEqual(self.conn.execute("SELECT n FROM guard_probe").fetchall(), [])

    def test_system_relay_hook_only_atomic(self):
        self.require_hook()
        self.canaries()
        calls, inner = [], []
        def hook(c, a, d, x):
            calls.append(a)
            inner.append(submit.file_system_relay(c, x, draft(bundle="system")))
        ctx = self.hook_ctx(hook)
        outer = submit.submit(self.conn, ctx, draft())
        self.assertEqual(calls, [outer])
        self.assertEqual(len(inner), 1)
        row = self.relay(inner[0].relay_id)
        self.assertEqual((row["sender_seat_id"], row["sender_special"],
                          row["submission_key"], row["draft_sha256"]), (None, "system", None, None))
        with self.assertRaises(RuntimeError):
            submit.file_system_relay(self.conn, ctx, draft())
        self.assert_free()
        for data, code in [
            (draft(to="v3-absent.planner"), "E-ADDRESS"),
            (draft(parent="#999999"), "E-PARENT-UNKNOWN"),
            (draft(parent="#%d" % outer.handle), "E-PARENT-NOT-MEMBER"),
            (draft(refs=("not-a-reference",)), "E-REF-SPELLING"),
        ]:
            with self.subTest(code=code):
                def bad(c, a, d, x):
                    submit.file_system_relay(c, x, draft(bundle="system-first"))
                    submit.file_system_relay(c, x, data)
                self.reject_hook(bad, code)

    def test_system_relay_cached_sql_not_forgeable(self):
        self.require_hook()
        class RecordingConnection(sqlite3.Connection):
            def execute(conn, sql, params=()):
                if sql.startswith("INSERT INTO relays "):
                    conn.last_relay_insert = (sql, params)
                return super().execute(sql, params)
        self.conn = sqlite3.connect(":memory:", factory=RecordingConnection)
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA foreign_keys=ON")
        schema.init_v3(self.conn)
        platform_rows(self.conn)
        self.canaries()
        attempted = []
        def hook(c, a, d, x):
            submit.file_system_relay(c, x, draft(bundle="system"))
            sql, params = c.last_relay_insert
            forged = list(params)
            forged[0], forged[1], forged[8], forged[13] = "forged", 999999, "forged", self.clock + 1000000
            attempted.append(sql)
            c.execute(sql, forged)  # identical cached engine INSERT text, new operands
        self.assertEqual(self.reject_hook(hook).params["kind"], "DatabaseError")
        self.assertEqual(len(attempted), 1)
        self.assertTrue(attempted[0].startswith("INSERT INTO relays "))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM relays WHERE id='forged'").fetchone(), (0,))

    def test_hook_baseexception_and_cleanup(self):
        self.require_hook()
        self.canaries()
        for signal in (KeyboardInterrupt(), SystemExit(7)):
            with self.subTest(signal=type(signal).__name__):
                before = self.counts()
                def hook(c, a, d, x):
                    c.execute("INSERT INTO fixture_owned VALUES (?,?)", ("signal", a.relay_id))
                    submit.file_system_relay(c, x, draft(bundle="system"))
                    raise signal
                with self.assertRaises(type(signal)) as caught:
                    submit.submit(self.conn, self.hook_ctx(hook, frozenset({"fixture_owned"})), draft())
                self.assertIs(caught.exception, signal)
                self.assertEqual(self.counts(), before)
                self.assertEqual(self.conn.execute("SELECT * FROM fixture_owned").fetchall(), [])
                self.assert_free()
        submit.submit(self.conn, self.hook_ctx(lambda c, a, d, x: None), draft())
        self.assert_free()
        with mock.patch.object(submit, "_write_transitions", side_effect=RuntimeError("engine fault")):
            with self.assertRaises(RuntimeError):
                self.submit(draft())
        self.assert_free()

    def test_hook_ended_transaction_guard(self):
        self.require_hook()
        self.canaries()
        self.conn.execute("INSERT INTO fixture_owned VALUES ('duplicate',NULL)")
        self.conn.commit()
        states = []
        def hook(c, a, d, x):
            # SQLite itself rolls the transaction back on this conflict.
            try:
                c.execute("INSERT OR ROLLBACK INTO fixture_owned VALUES ('duplicate',?)", (a.relay_id,))
            except sqlite3.DatabaseError:
                pass
            states.append(c.in_transaction)
        try:
            outcome = self.reject_hook(hook)
        except BaseException as error:
            outcome = error
        self.assertEqual(states, [False])
        self.assertIsInstance(outcome, errors.EngineError)
        self.assertEqual(outcome.cause_key, "error-admission-hook-ended-transaction-cause")
        self.assertNotIn("kind", outcome.params)

    def test_hook_ended_transaction_guard_uncaught(self):
        self.require_hook()
        self.canaries()
        self.conn.execute("INSERT INTO fixture_owned VALUES ('duplicate',NULL)")
        self.conn.commit()
        tables = (*TABLES, "fixture_owned", "fixture_other")
        before = {table: self.conn.execute("SELECT * FROM " + table).fetchall()
                  for table in tables}
        def hook(c, a, d, x):
            c.execute("INSERT OR ROLLBACK INTO fixture_owned VALUES ('duplicate',?)",
                      (a.relay_id,))
        try:
            outcome = submit.submit(
                self.conn, self.hook_ctx(hook, frozenset({"fixture_owned"})), draft())
        except BaseException as error:
            outcome = error
        self.assertIsInstance(outcome, errors.EngineError)
        self.assertEqual(outcome.code, "E-ADMISSION-HOOK")
        self.assertEqual(outcome.cause_key, "error-admission-hook-ended-transaction-cause")
        self.assertNotIn("kind", outcome.params)
        for table, rows in before.items():
            after = self.conn.execute("SELECT * FROM " + table).fetchall()
            if table == "refusals":
                self.assertEqual(len(after), len(rows) + 1)
                self.assertEqual(after[:-1], rows)
            else:
                self.assertEqual(after, rows, table)
        self.assertEqual(self.conn.execute(
            "SELECT code FROM refusals ORDER BY id DESC LIMIT 1").fetchone(),
            ("E-ADMISSION-HOOK",))
        self.assert_free()

    def test_hook_allowed_actions_admit(self):
        self.require_hook()
        self.canaries()
        expected_recursive = [(n,) for n in range(1, 4)]
        expected_count = self.conn.execute("SELECT count(*) FROM relays").fetchone()[0] + 1
        seen = {}
        def hook(c, a, d, x):
            c.execute("INSERT INTO fixture_owned VALUES ('updated',?)", (a.relay_id,))
            c.execute("INSERT INTO fixture_owned VALUES ('deleted',?)", (a.relay_id,))
            c.execute("UPDATE fixture_owned SET id='kept' WHERE id='updated'")
            c.execute("DELETE FROM fixture_owned WHERE id='deleted'")
            seen["recursive"] = c.execute(
                "WITH RECURSIVE seq(n) AS "
                "(SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<3) "
                "SELECT n FROM seq ORDER BY n").fetchall()
            seen["count"] = c.execute("SELECT count(*) FROM relays").fetchone()[0]
        try:
            outcome = submit.submit(
                self.conn, self.hook_ctx(hook, frozenset({"fixture_owned"})), draft())
        except BaseException as error:
            outcome = error
        self.assertIsInstance(outcome, submit.Admitted)
        self.assertEqual(seen.get("recursive"), expected_recursive)
        self.assertEqual(seen.get("count"), expected_count)
        self.assertEqual(
            self.conn.execute("SELECT * FROM fixture_owned ORDER BY id").fetchall(),
            [("kept", outcome.relay_id)])
        self.assert_free()

    def test_hook_default_preserves_existing(self):
        self.require_hook()
        ctx = self.ctx()
        self.assertIsNone(ctx.after_admit)
        self.assertEqual(ctx.after_admit_writes, frozenset())
        got = submit.submit(self.conn, ctx, draft())
        self.assertEqual(self.relay(got.relay_id)["subject"], "s")
        self.assert_free()


class TestAdmissionHookAtomicity(Store):
    """Breaks: post-rollback durability, partial internal filing and unsafe hook errors."""

    def test_submit_without_autocommit_attribute_admits(self):
        # Breaks: admission reads the 3.12-only attribute on a 3.11 connection.
        class WithoutAutocommit(sqlite3.Connection):
            @property
            def autocommit(self):
                raise AttributeError("autocommit is unavailable")

        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "legacy.db"
            conn = sqlite3.connect(path, factory=WithoutAutocommit)
            try:
                conn.execute("PRAGMA foreign_keys=ON")
                schema.init_v3(conn)
                platform_rows(conn)
                receipt = submit.submit(conn, self.ctx(), draft())
            finally:
                conn.close()
            fresh = sqlite3.connect(path)
            try:
                self.assertEqual(fresh.execute("SELECT count(*) FROM relays").fetchone(), (1,))
                self.assertEqual(fresh.execute("SELECT id FROM relays").fetchone(),
                                 (receipt.relay_id,))
            finally:
                fresh.close()

    def file_store(self, path, *, mode="legacy", conflict_rollback=False):
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        conn.execute("PRAGMA foreign_keys=ON")
        schema.init_v3(conn)
        platform_rows(conn)
        conflict = " ON CONFLICT ROLLBACK" if conflict_rollback else ""
        conn.executescript(
            "CREATE TABLE fixture_owned (id TEXT PRIMARY KEY" + conflict
            + ", relay_id TEXT REFERENCES relays(id));"
            "INSERT INTO fixture_owned VALUES ('duplicate',NULL);")
        if mode == "isolation-none":
            conn.isolation_level = None
        elif mode == "autocommit-true":
            conn.autocommit = True
        elif mode == "autocommit-false":
            conn.autocommit = False
        return conn

    def file_state(self, path):
        conn = sqlite3.connect(path)
        try:
            return {table: conn.execute("SELECT count(*) FROM " + table).fetchone()[0]
                    for table in TABLES + ("fixture_owned",)}
        finally:
            conn.close()

    def assert_file_free(self, conn):
        self.assertFalse(conn.in_transaction)
        self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone(), (1,))
        conn.execute("BEGIN")
        conn.execute("ROLLBACK")

    def test_hook_rows_never_outlive_rolled_back_admission(self):
        # A cached VM must not write after SQLite rolls back the admission.
        observed, expected = [], []
        modes = ("legacy", "isolation-none")
        if hasattr(sqlite3.Connection, "autocommit"):
            modes += ("autocommit-true",)
        attacks = ("fresh-cte", "cached-cte", "table-rollback", "plain")
        cte = "WITH value(id,relay_id) AS (VALUES (?,?)) INSERT INTO fixture_owned SELECT * FROM value"
        with tempfile.TemporaryDirectory() as name, mock.patch.dict(
                schema.TABLE_OWNERS, {"fixture_owned": "authority"}):
            for mode in modes:
                path = Path(name) / (mode + "-control.db")
                conn = self.file_store(path, mode=mode)
                def control(c, a, d, x):
                    c.execute("INSERT INTO fixture_owned VALUES (?,?)", ("control", a.relay_id))
                ctx = replace(self.ctx(), after_admit=control,
                              after_admit_writes=frozenset({"fixture_owned"}))
                submit.submit(conn, ctx, draft())
                state = self.file_state(path)
                self.assertEqual((state["relays"], state["fixture_owned"], state["refusals"]),
                                 (1, 2, 0))
                self.assert_file_free(conn)
                for attack in attacks:
                    path = Path(name) / (mode + "-" + attack + ".db")
                    conn = self.file_store(path, mode=mode,
                                           conflict_rollback=attack == "table-rollback")
                    before = self.file_state(path)
                    def hook(c, a, d, x):
                        if attack == "cached-cte":
                            c.execute(cte, ("warmed", a.relay_id))
                        sql = ("INSERT INTO fixture_owned VALUES ('duplicate',NULL)"
                               if attack == "table-rollback" else
                               "INSERT OR ROLLBACK INTO fixture_owned VALUES ('duplicate',NULL)")
                        try:
                            c.execute(sql)
                        except sqlite3.DatabaseError:
                            pass
                        try:
                            c.execute("INSERT INTO fixture_owned VALUES (?,?)"
                                      if attack == "plain" else cte, ("after", None))
                        except sqlite3.DatabaseError:
                            pass
                    ctx = replace(self.ctx(), after_admit=hook,
                                  after_admit_writes=frozenset({"fixture_owned"}))
                    refusal = None
                    try:
                        submit.submit(conn, ctx, draft())
                    except BaseException as error:
                        refusal = error.code if isinstance(error, errors.EngineError) else type(error).__name__
                    state = self.file_state(path)
                    want = dict(before)
                    want["refusals"] += 1
                    observed.append((mode, attack, refusal, state))
                    expected.append((mode, attack, "E-ADMISSION-HOOK", want))
                    self.assert_file_free(conn)
            if hasattr(sqlite3.Connection, "autocommit"):
                path = Path(name) / "unsupported.db"
                conn = self.file_store(path, mode="autocommit-false")
                before, statements = self.file_state(path), []
                conn.set_trace_callback(statements.append)
                outcome = None
                try:
                    submit.submit(conn, self.ctx(), draft())
                except (ValueError, sqlite3.OperationalError) as error:
                    outcome = type(error).__name__
                finally:
                    conn.set_trace_callback(None)
                observed.append(("autocommit-false", outcome, statements, self.file_state(path)))
                expected.append(("autocommit-false", "ValueError", [], before))
            else:
                self.assertFalse(hasattr(self.conn, "autocommit"))
        self.assertEqual(observed, expected,
                         "hook writes must not survive a rolled-back admission in any supported mode")

    def test_system_filing_failure_leaves_no_rows(self):
        # A caught internal FK failure must not commit its earlier table writes.
        snapshots, filed = [], []
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "caught.db"
            conn = self.file_store(path)
            check = Path(name) / "check.txt"
            check.write_text("real finding evidence\n")
            bad = draft(kind="REVIEW", verdict="must-revise", bundle="failed-system", subject="failed-system",
                        refs=("file:" + str(check),), findings=("blocking 1 failed filing",))
            def hook(c, a, d, x):
                before = {table: c.execute("SELECT count(*) FROM " + table).fetchone()[0]
                          for table in TABLES}
                try:
                    submit.file_system_relay(c, x, bad)
                except sqlite3.IntegrityError:
                    pass
                else:
                    self.fail("the system finding must fail its real seat foreign key")
                after = {table: c.execute("SELECT count(*) FROM " + table).fetchone()[0]
                         for table in TABLES}
                snapshots.append((before, after))
                filed.append(submit.file_system_relay(
                    c, x, draft(bundle="valid-system", subject="valid-system")))
            # This atomicity fixture deliberately counts every table, including bodies.
            submit.submit(conn, replace(self.ctx(), after_admit=hook,
                                        after_admit_reads_denied=frozenset()), draft())
            self.assertEqual(len(filed), 1)
            reader = sqlite3.connect(path)
            try:
                self.assertEqual(reader.execute(
                    "SELECT count(*) FROM relays WHERE subject='valid-system'").fetchone(), (1,))
                failed_rows = reader.execute(
                    "SELECT count(*) FROM relays WHERE subject='failed-system'").fetchone()[0]
            finally:
                reader.close()
            self.assert_file_free(conn)
            control_path = Path(name) / "propagated.db"
            control = self.file_store(control_path)
            before = self.file_state(control_path)
            def propagates(c, a, d, x):
                submit.file_system_relay(c, x, bad)
            with self.assertRaises(errors.EngineError):
                submit.submit(control, replace(self.ctx(), after_admit=propagates), draft())
            want = dict(before)
            want["refusals"] += 1
            self.assertEqual(self.file_state(control_path), want)
            self.assert_file_free(control)
        self.assertEqual((snapshots[0][1], failed_rows), (snapshots[0][0], 0),
                         "caught system filing failure must roll back all of its own rows")

    def test_hook_exception_kind_fallback(self):
        observed = []
        for kind in (type("ÖFault", (Exception,), {}), type("bad-name", (Exception,), {})):
            before = self.counts()
            private_message = "PRIVATE-HOOK-PAYLOAD-739"
            def hook(c, a, d, x):
                raise kind(private_message)
            error = None
            try:
                submit.submit(self.conn, replace(self.ctx(), after_admit=hook), draft())
            except (errors.EngineError, ValueError) as caught:
                error = caught
            want = dict(before)
            want["refusals"] += 1
            observed.append((isinstance(error, errors.EngineError),
                             getattr(error, "code", None),
                             getattr(error, "params", {}).get("kind"),
                             self.counts() == want,
                             private_message not in "".join(traceback.format_exception(error))))
            TestAdmissionHook.assert_free(self)
        self.assertEqual(observed, [(True, "E-ADMISSION-HOOK", "Exception", True, True)] * 2)

    def test_hook_name_fallback(self):
        observed = []
        for raises in (True, False):
            def hook(c, a, d, x):
                if raises:
                    raise RuntimeError("private hook failure")
            hook.__module__ = None
            before = self.counts()
            outcome = None
            try:
                outcome = submit.submit(self.conn, replace(self.ctx(), after_admit=hook), draft())
            except (errors.EngineError, TypeError) as error:
                outcome = error
            if raises:
                want = dict(before)
                want["refusals"] += 1
                observed.append((getattr(outcome, "code", None),
                                 getattr(outcome, "params", {}).get("hook"),
                                 self.counts() == want))
            else:
                observed.append((isinstance(outcome, submit.Admitted),
                                 self.counts()["relays"] == before["relays"] + 1))
            TestAdmissionHook.assert_free(self)
        self.assertEqual(observed, [("E-ADMISSION-HOOK", "relay_engine.submit.unknown_hook", True),
                                    (True, True)])

    def test_hook_closing_connection_raising_discloses_nothing(self):
        private_message = "PRIVATE-CLOSED-HOOK-PAYLOAD-918"
        disclosed = []
        with tempfile.TemporaryDirectory() as name, mock.patch.dict(
                schema.TABLE_OWNERS, {"fixture_owned": "authority"}):
            for closing in (True, False):
                path = Path(name) / ("closed-raise.db" if closing else "open-raise.db")
                conn = self.file_store(path)
                before = self.file_state(path)
                def hook(c, a, d, x):
                    c.execute("INSERT INTO fixture_owned VALUES (?,?)", ("raised", a.relay_id))
                    if closing:
                        c.close()
                    raise RuntimeError(private_message)
                outcome = None
                try:
                    outcome = submit.submit(conn, replace(self.ctx(), after_admit=hook,
                                  after_admit_writes=frozenset({"fixture_owned"})), draft())
                except BaseException as caught:
                    outcome = caught
                want = dict(before)
                if closing:
                    self.assertIsInstance(outcome, sqlite3.ProgrammingError)
                    self.assertEqual(str(outcome), "the admission hook closed the store connection")
                else:
                    self.assertIsInstance(outcome, errors.EngineError)
                    self.assertEqual(outcome.code, "E-ADMISSION-HOOK")
                    self.assertEqual(outcome.params["kind"], "RuntimeError")
                    want["refusals"] += 1
                    self.assert_file_free(conn)
                self.assertEqual(self.file_state(path), want)
                self.assertNotIn(conn, submit._HOOK_FRAMES)
                pending, seen = [outcome], set()
                while pending:
                    error = pending.pop()
                    if error is None or id(error) in seen:
                        continue
                    seen.add(id(error))
                    self.assertNotIn(private_message, str(error))
                    pending.extend((error.__cause__, error.__context__))
                disclosed.append(private_message in "".join(traceback.format_exception(outcome)))
        self.assertEqual(disclosed, [False, False],
                         "closed and open hook failures must not disclose the private payload")

    def test_hook_closing_connection_cleans_frame(self):
        with tempfile.TemporaryDirectory() as name, mock.patch.dict(
                schema.TABLE_OWNERS, {"fixture_owned": "authority"}):
            path = Path(name) / "closed.db"
            conn = self.file_store(path)
            before = self.file_state(path)
            def hook(c, a, d, x):
                c.execute("INSERT INTO fixture_owned VALUES (?,?)", ("closed", a.relay_id))
                c.close()
            outcome = None
            try:
                outcome = submit.submit(conn, replace(self.ctx(), after_admit=hook,
                              after_admit_writes=frozenset({"fixture_owned"})), draft())
            except BaseException as caught:
                outcome = caught
            self.assertIsInstance(outcome, sqlite3.ProgrammingError)
            self.assertEqual(str(outcome), "the admission hook closed the store connection")
            self.assertIsNone(outcome.__cause__)
            self.assertIsNone(outcome.__context__)
            self.assertEqual(self.file_state(path), before)
            self.assertNotIn(conn, submit._HOOK_FRAMES,
                             "closing a hook connection must not leak its ownership frame")

    def test_hook_closing_connection_interrupt_propagates(self):
        with tempfile.TemporaryDirectory() as name, mock.patch.dict(
                schema.TABLE_OWNERS, {"fixture_owned": "authority"}):
            path = Path(name) / "closed-interrupt.db"
            conn = self.file_store(path)
            before = self.file_state(path)
            interrupt = KeyboardInterrupt("closed-hook-interrupt")
            def hook(c, a, d, x):
                c.execute("INSERT INTO fixture_owned VALUES (?,?)", ("interrupt", a.relay_id))
                c.close()
                raise interrupt
            outcome = None
            try:
                outcome = submit.submit(conn, replace(self.ctx(), after_admit=hook,
                              after_admit_writes=frozenset({"fixture_owned"})), draft())
            except BaseException as caught:
                outcome = caught
            self.assertIs(outcome, interrupt)
            self.assertEqual(self.file_state(path), before)
            self.assertNotIn(conn, submit._HOOK_FRAMES)

    def test_hook_writes_outside_main_refused(self):
        with tempfile.TemporaryDirectory() as name, mock.patch.dict(
                schema.TABLE_OWNERS, {"fixture_owned": "authority"}):
            for database in ("fixture_attached", "temp"):
                with self.subTest(database=database):
                    path = Path(name) / (database + ".db")
                    conn = self.file_store(path)
                    conn.execute("ATTACH ':memory:' AS fixture_attached")
                    conn.execute("CREATE TABLE fixture_attached.fixture_owned (id TEXT PRIMARY KEY, relay_id TEXT)")
                    conn.execute("CREATE TEMP TABLE fixture_owned (id TEXT PRIMARY KEY, relay_id TEXT)")
                    before = self.file_state(path)
                    def hook(c, a, d, x):
                        c.execute("INSERT INTO " + database + ".fixture_owned VALUES (?,?)",
                                  ("outside", a.relay_id))
                    outcome = None
                    try:
                        outcome = submit.submit(conn, replace(self.ctx(), after_admit=hook,
                                      after_admit_writes=frozenset({"fixture_owned"})), draft())
                    except BaseException as caught:
                        outcome = caught
                    self.assertIsInstance(outcome, errors.EngineError)
                    self.assertEqual(outcome.code, "E-ADMISSION-HOOK")
                    want = dict(before)
                    want["refusals"] += 1
                    self.assertEqual(self.file_state(path), want)
                    for target in ("fixture_attached", "temp"):
                        self.assertEqual(conn.execute("SELECT * FROM " + target + ".fixture_owned").fetchall(), [])
                    self.assert_file_free(conn)

    def test_system_filing_with_foreign_context_refused(self):
        with tempfile.TemporaryDirectory() as name:
            conn = self.file_store(Path(name) / "foreign-context.db")
            foreign_ctx = self.ctx(sender=FOREIGN, git_state=None)
            attempts = []
            def hook(c, a, d, x):
                try:
                    attempts.append(submit.file_system_relay(
                        c, foreign_ctx, draft(to=FOREIGN.address, bundle="foreign-system")))
                except BaseException as caught:
                    attempts.append(caught)
            outcome = None
            try:
                outcome = submit.submit(conn, replace(self.ctx(), after_admit=hook), draft())
            except BaseException as caught:
                outcome = caught
            self.assertIsInstance(outcome, submit.Admitted)
            self.assertEqual(len(attempts), 1)
            self.assertIsInstance(attempts[0], RuntimeError)
            self.assertEqual(str(attempts[0]),
                             "system filing requires this connection's active admission hook")
            self.assertEqual(conn.execute("SELECT project_id, count(*) FROM relays GROUP BY project_id").fetchall(),
                             [(PROJECT, 1)])
            self.assert_file_free(conn)


    def test_hook_closing_connection_engine_error_discloses_nothing(self):
        private_message = "PRIVATE-CLOSED-ENGINEERROR-PAYLOAD-467"
        with tempfile.TemporaryDirectory() as name, mock.patch.dict(
                schema.TABLE_OWNERS, {"fixture_owned": "authority"}):
            for route in ("raised", "system-filing"):
                with self.subTest(route=route):
                    path = Path(name) / (route + ".db")
                    conn = self.file_store(path)
                    before = self.file_state(path)
                    def hook(c, a, d, x):
                        c.execute("INSERT INTO fixture_owned VALUES (?,?)",
                                  ("engine-error", a.relay_id))
                        if route == "raised":
                            c.close()
                            try:
                                raise RuntimeError(private_message)
                            except RuntimeError:
                                raise errors.error_for("E-SUBMISSION-KEY-REUSED")
                        else:
                            try:
                                submit.file_system_relay(
                                    c, x, ("invalid " + private_message + "\n").encode())
                            except errors.EngineError:
                                c.close()
                                raise
                    outcome = None
                    try:
                        outcome = submit.submit(conn, replace(self.ctx(), after_admit=hook,
                                      after_admit_writes=frozenset({"fixture_owned"})), draft())
                    except BaseException as caught:
                        outcome = caught
                    self.assertIsInstance(outcome, sqlite3.ProgrammingError)
                    self.assertEqual(str(outcome), "the admission hook closed the store connection")
                    self.assertIsNone(outcome.__cause__)
                    self.assertIsNone(outcome.__context__)
                    pending, seen = [outcome], set()
                    while pending:
                        error = pending.pop()
                        if error is None or id(error) in seen:
                            continue
                        seen.add(id(error))
                        self.assertNotIn(private_message, str(error))
                        pending.extend((error.__cause__, error.__context__))
                    self.assertNotIn(private_message, "".join(traceback.format_exception(outcome)))
                    self.assertEqual(self.file_state(path), before)
                    self.assertNotIn(conn, submit._HOOK_FRAMES)


class TestHookWriteOwners(Store):
    """Breaks: a hook may write a table whose declared owner is not Authority (slice 2a D1)."""

    def test_hook_write_owner_allowlist(self):
        message = "after_admit_writes names only declared hook-owned tables"
        with mock.patch.dict(schema.TABLE_OWNERS, {"fixture_owned": "authority"}):
            ctx = replace(self.ctx(), after_admit_writes=frozenset({"fixture_owned"}))
            self.assertEqual(ctx.after_admit_writes, frozenset({"fixture_owned"}))
        for owner in ("console", "store", "test-only"):
            with mock.patch.dict(schema.TABLE_OWNERS, {"fixture_owned": owner}):
                with self.assertRaises(ValueError, msg=owner) as caught:
                    replace(self.ctx(), after_admit_writes=frozenset({"fixture_owned"}))
                self.assertEqual(str(caught.exception), message)
        for table, owner in sorted(schema.TABLE_OWNERS.items()):
            if owner == "authority":
                ctx = replace(self.ctx(), after_admit_writes=frozenset({table}))
                self.assertEqual(ctx.after_admit_writes, frozenset({table}), table)
            else:
                with self.assertRaises(ValueError, msg=table) as caught:
                    replace(self.ctx(), after_admit_writes=frozenset({table}))
                self.assertEqual(str(caught.exception), message)


class TestSenderCheck(Store):
    """Breaks: a served sender replays or admits on a binding that is no longer current, or its
    check writes, nests or holds a transaction across preparation (slice 2a D6, D7)."""

    def checked(self, check, **kwargs):
        return replace(self.ctx(**kwargs), sender_check=check)

    def recorder(self, raising=()):
        """A check counting its calls and recording the transaction state at each; it raises
        E-SENDER-NOT-CURRENT on the calls numbered in raising."""
        calls = []

        def check(conn):
            calls.append(conn.in_transaction)
            if len(calls) in raising:
                raise errors.error_for("E-SENDER-NOT-CURRENT", reason="key_replaced")
        return check, calls

    def last_refusal(self):
        return self.conn.execute("SELECT project_id, coalesce(seat_id, special), code FROM refusals"
                                 " ORDER BY id DESC LIMIT 1").fetchone()

    def test_replay_in_snapshot_issues_no_transaction_statement(self):
        self.assertTrue(hasattr(submit, "replay_in_snapshot"), "snapshot replay helper is missing")
        data = draft()
        prior = self.submit(data, submission_key="snapshot")
        check, calls = self.recorder()
        ctx = self.checked(check, submission_key="snapshot")
        trace = []
        self.conn.execute("PRAGMA query_only=ON")
        self.conn.execute("BEGIN")
        try:
            self.conn.set_trace_callback(trace.append)
            self.assertEqual(submit.replay_in_snapshot(self.conn, ctx, data), prior)
            self.assertTrue(self.conn.in_transaction)
        finally:
            self.conn.set_trace_callback(None)
            self.conn.rollback()
            self.conn.execute("PRAGMA query_only=OFF")
        self.assertEqual(calls, [True])
        self.assertTrue(any(statement.lstrip().upper().startswith("SELECT ") for statement in trace))
        self.assertFalse({"BEGIN", "COMMIT", "END", "ROLLBACK", "SAVEPOINT", "RELEASE"}
                         & {statement.split()[0].upper() for statement in trace})

    def test_replay_in_snapshot_answers_and_refuses(self):
        self.assertTrue(hasattr(submit, "replay_in_snapshot"), "snapshot replay helper is missing")
        data = draft(subject="original")
        prior = self.submit(data, submission_key="snapshot")
        check, calls = self.recorder(raising=(4,))
        ctx = self.checked(check, submission_key="snapshot")
        self.conn.execute("PRAGMA query_only=ON")
        self.conn.execute("BEGIN")
        try:
            missing = replace(ctx, submission_key="missing")
            self.assertIsNone(submit.replay_in_snapshot(self.conn, missing, data))
            self.assertEqual(submit.replay_in_snapshot(self.conn, ctx, data), prior)
            with self.assertRaises(errors.EngineError) as changed:
                submit.replay_in_snapshot(self.conn, ctx, draft(subject="changed"))
            self.assertEqual(changed.exception.code, "E-SUBMISSION-KEY-REUSED")
            with self.assertRaises(errors.EngineError) as stale:
                submit.replay_in_snapshot(self.conn, ctx, data)
            self.assertEqual(stale.exception.code, "E-SENDER-NOT-CURRENT")
            self.assertEqual(stale.exception.params["reason"], "key_replaced")
            self.assertTrue(self.conn.in_transaction)
        finally:
            self.conn.rollback()
            self.conn.execute("PRAGMA query_only=OFF")
        self.assertEqual(calls, [True, True, True, True])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM refusals").fetchone(), (0,))

    def test_replay_in_snapshot_needs_transaction(self):
        self.assertTrue(hasattr(submit, "replay_in_snapshot"), "snapshot replay helper is missing")
        check, calls = self.recorder()
        self.assertFalse(self.conn.in_transaction)
        with self.assertRaises(RuntimeError):
            submit.replay_in_snapshot(self.conn, self.checked(check), draft())
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(calls, [])

    def test_sender_check_once_per_path(self):
        self.checked(None)  # the field exists, or this test errors here
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, "store.sqlite3")
        conn = submit.open_store(path)
        self.addCleanup(conn.close)
        conn.execute("PRAGMA journal_mode = WAL").fetchone()
        platform_rows(conn)
        other = sqlite3.connect(path, timeout=0, isolation_level=None)
        self.addCleanup(other.close)
        calls, writer, parsed = [], [], []

        def check(c):
            calls.append(c.in_transaction)
            c.execute("SELECT count(*) FROM seats").fetchone()
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute("ROLLBACK")
                writer.append("free")
            except sqlite3.OperationalError as error:
                writer.append("busy" if "locked" in str(error) else str(error))
        real = header.parse

        def parse(data):
            parsed.append(conn.in_transaction)
            return real(data)
        ctx = replace(submit.SubmitContext(PLANNER, GIT_STATE, self.now, self.directory,
                                           submission_key="once"), sender_check=check)
        data = draft(subject="once")
        with mock.patch.object(header, "parse", side_effect=parse):
            first = snapshot_outcome(lambda: submit.submit(conn, ctx, data))
            self.assertIsInstance(first[1], submit.Admitted, first)
            self.assertEqual((calls, writer, parsed), ([True, True], ["free", "busy"], [False]))
            self.assertFalse(conn.in_transaction)
            del calls[:], writer[:], parsed[:]
            again = snapshot_outcome(lambda: submit.submit(conn, ctx, data))
        self.assertEqual(again, ("ok", first[1]))
        self.assertEqual((calls, writer, parsed), ([True], ["free"], []))
        self.assertFalse(conn.in_transaction)

    def test_sender_check_refuses_stale_sender(self):
        stale, stale_calls = self.recorder(raising={1})
        ctx = self.checked(stale, submission_key="committed")
        data = draft(subject="stale")
        self.assertIsInstance(self.submit(data, submission_key="committed"), submit.Admitted)
        cases = ((ctx, data, stale_calls, 1),)
        fresh, fresh_calls = self.recorder(raising={1})
        cases += ((self.checked(fresh, submission_key="fresh"), draft(subject="fresh"), fresh_calls, 1),)
        late, late_calls = self.recorder(raising={2})
        cases += ((self.checked(late, submission_key="late"), draft(subject="late"), late_calls, 2),)
        for case_ctx, case_data, calls, expected_calls in cases:
            before = self.counts()
            kind, _ = snapshot_outcome(lambda: submit.submit(self.conn, case_ctx, case_data))
            after = self.counts()
            refusals = after.pop("refusals") - before.pop("refusals")
            self.assertEqual((kind, len(calls), refusals, after), ("E-SENDER-NOT-CURRENT", expected_calls, 1,
                                                                   before), case_ctx.submission_key)
            self.assertEqual(self.last_refusal(), (PROJECT, PLANNER.seat_id, "E-SENDER-NOT-CURRENT"))
            self.assertFalse(self.conn.in_transaction)

    def test_sender_check_replay_without_preparation(self):
        passing, calls = self.recorder()
        hooked = []
        ctx = replace(self.checked(passing, submission_key="cited"),
                      after_admit=lambda conn, admitted, parsed, context: hooked.append(admitted))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cited = Path(os.path.realpath(folder.name)) / "cited"
        cited.write_bytes(b"cited\n")
        data = draft(subject="cited", refs=("file:" + str(cited),))
        first = snapshot_outcome(lambda: submit.submit(self.conn, ctx, data))
        self.assertIsInstance(first[1], submit.Admitted, first)
        self.assertEqual(len(hooked), 1)
        cited.unlink()
        del calls[:]
        before = self.counts()
        again = snapshot_outcome(lambda: submit.submit(self.conn, ctx, data))
        self.assertEqual((again, len(calls), len(hooked), self.counts()), (("ok", first[1]), 1, 1, before))
        other = snapshot_outcome(lambda: submit.submit(self.conn, ctx, draft(subject="other")))
        self.assertEqual(other[0], "E-SUBMISSION-KEY-REUSED", other)
        self.assertEqual(len(hooked), 1)

    def test_sender_check_read_only(self):
        denied = "not authorized"
        attempts = {
            "insert": (lambda c: c.execute("INSERT INTO seats (id, team_instance_id, role, state)"
                                           " VALUES ('seat-new', 't1', 'planner', 'occupied')"), denied),
            "commit": (lambda c: c.execute("COMMIT"), denied),
            "attach": (lambda c: c.execute("ATTACH DATABASE ':memory:' AS attached"), denied),
            "pragma": (lambda c: c.execute("PRAGMA foreign_keys = OFF"), denied),
            "bodies": (lambda c: c.execute("SELECT body FROM bodies LIMIT 1").fetchone(),
                       "access to bodies.body is prohibited"),
        }
        for name, (attempt, message) in attempts.items():
            calls = []
            ctx = self.checked(lambda c: calls.append(name) or attempt(c))
            before = self.counts()
            outcome = snapshot_outcome(lambda: submit.submit(self.conn, ctx, draft(subject=name)))
            self.assertIsInstance(outcome[1], sqlite3.DatabaseError, (name, outcome))
            # The pre-lock check's own attempt is refused, so the check runs once and the lock is never taken.
            self.assertEqual((str(outcome[1]), len(calls)), (message, 1), name)
            self.assertEqual(self.counts(), before, name)
            self.assertFalse(self.conn.in_transaction, name)
            self.assertEqual(self.conn.execute("SELECT count(*) FROM seats WHERE id = 'seat-new'")
                             .fetchone(), (0,), name)
            self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone(), (1,), name)
        ctx = self.checked(lambda c: c.execute("SELECT count(*) FROM seats").fetchone())
        outcome = snapshot_outcome(lambda: submit.submit(self.conn, ctx, draft(subject="reads")))
        self.assertIsInstance(outcome[1], submit.Admitted, outcome)

    def test_sender_check_cannot_nest(self):
        inner = []
        nesting = self.checked(lambda c: inner.append(
            snapshot_outcome(lambda: submit.submit(c, self.ctx(), draft(subject="inner")))))
        outcome = snapshot_outcome(lambda: submit.submit(self.conn, nesting, draft(subject="outer")))
        self.assertIsInstance(outcome[1], submit.Admitted, outcome)
        self.assertEqual([(kind, str(error)) for kind, error in inner],
                         [("DatabaseError", "nested admission is not allowed during a sender check")] * 2)
        filing = self.checked(lambda c: inner.append(
            snapshot_outcome(lambda: submit.file_system_relay(c, filing, draft(bundle="system")))))
        del inner[:]
        outcome = snapshot_outcome(lambda: submit.submit(self.conn, filing, draft(subject="filing")))
        self.assertIsInstance(outcome[1], submit.Admitted, outcome)
        self.assertEqual([kind for kind, _ in inner], ["RuntimeError"] * 2)
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("PRAGMA foreign_keys = ON")
        schema.init_v3(conn)
        platform_rows(conn)
        closing = self.checked(lambda c: c.close())
        outcome = snapshot_outcome(lambda: submit.submit(conn, closing, draft(subject="closing")))
        self.assertEqual((outcome[0], str(outcome[1])),
                         ("ProgrammingError", "the sender check closed the store connection"))

    def test_sender_check_read_guard_keeps_frame(self):
        """Breaks: a nested read guard replaces or clears the sender check's authorizer."""
        with self.subTest(case="write_after_guard"):
            seen = []

            def write_after_guard(c):
                with submit.read_guard(c):
                    seen.append(c.execute("SELECT count(*) FROM seats").fetchone())
                c.execute("INSERT INTO seats (id, team_instance_id, role, state)"
                          " VALUES ('seat-check-guard', 't9', 'implementer', 'occupied')")
            before = self.counts()
            outcome = snapshot_outcome(lambda: submit.submit(
                self.conn, self.checked(write_after_guard), draft(subject="guard-write")))
            self.assertIsInstance(outcome[1], sqlite3.DatabaseError, outcome)
            self.assertEqual(str(outcome[1]), "not authorized")
            self.assertEqual(len(seen), 1)
            self.assertEqual(self.counts(), before)
            self.assertEqual(self.conn.execute(
                "SELECT count(*) FROM seats WHERE id='seat-check-guard'").fetchone(), (0,))
            self.assertFalse(self.conn.in_transaction)

        with self.subTest(case="extra_denials"):
            def extra_denials(c):
                with submit.read_guard(c, frozenset({"bodies", "edges"})):
                    c.execute("SELECT count(*) FROM seats").fetchone()
            before = self.counts()
            ctx = replace(self.checked(extra_denials),
                          after_admit_reads_denied=frozenset({"bodies"}))
            outcome = snapshot_outcome(lambda: submit.submit(
                self.conn, ctx, draft(subject="guard-extra-denials")))
            self.assertIsInstance(outcome[1], RuntimeError, outcome)
            self.assertEqual(str(outcome[1]),
                "a read guard inside a sender check cannot deny more than the check's own read denials")
            self.assertEqual(self.counts(), before)
            self.assertFalse(self.conn.in_transaction)

        with self.subTest(case="subset_restores"):
            seen = []

            def subset(c):
                with submit.read_guard(c, frozenset({"bodies"})):
                    seen.append(c.execute("SELECT count(*) FROM seats").fetchone())
            outcome = snapshot_outcome(lambda: submit.submit(
                self.conn, self.checked(subset), draft(subject="guard-subset")))
            self.assertIsInstance(outcome[1], submit.Admitted, outcome)
            self.assertEqual(len(seen), 2)
            self.assertFalse(self.conn.in_transaction)
            changed = self.conn.execute("UPDATE seats SET state = state WHERE id = ?",
                                        (PLANNER.seat_id,))
            self.assertEqual(changed.rowcount, 1)
            self.conn.rollback()

    def test_sender_check_none_unchanged(self):
        ctx = replace(self.ctx(submission_key="plain"), sender_check=None)
        data = draft(subject="plain")
        first = submit.submit(self.conn, ctx, data)
        parsed = []
        real = header.parse
        with mock.patch.object(header, "parse", side_effect=lambda d: parsed.append(d) or real(d)):
            outcome = snapshot_outcome(lambda: submit.submit(self.conn, ctx, data))
        self.assertEqual((outcome, parsed), (("ok", first), []))


class TestAdmissionKeyBoundary(Store):
    """Breaks: accepting a key SQLite cannot store or outside the UTF-8 byte bound."""

    def test_key_boundary_refuses_unstorable_keys(self):
        refused = []
        for key in ("\x00abc", "a\x00", "\udcff", "é" * 128 + "x"):
            try:
                self.ctx(submission_key=key)
            except ValueError:
                refused.append(True)
            else:
                refused.append(False)
        for key in ("é" * 128, "ключ"):
            ctx = self.ctx(submission_key=key)
            data = draft(subject="key boundary " + key[:1])
            admitted = submit.submit(self.conn, ctx, data)
            before = self.counts()
            self.assertEqual(submit.submit(self.conn, ctx, data), admitted)
            self.assertEqual(self.counts(), before)
        self.assertEqual(refused, [True, True, True, True],
                         "SubmitContext must refuse unstorable and over-256-byte keys")


def snapshot_outcome(action):
    try:
        return ("ok", action())
    except Exception as exc:
        return (getattr(exc, "code", type(exc).__name__), exc)


class FakeStore:
    """An in-memory evidence store that counts what it was asked to keep."""

    def __init__(self):
        self.objects, self.puts = ({}, 0)

    def put(self, data):
        self.puts += 1
        key = hashlib.sha256(data).hexdigest()
        self.objects[key] = bytes(data)
        return key

    def get(self, sha256):
        return self.objects[sha256]

    def captured_by(self, sha256):
        return "fixture" if sha256 in self.objects else None

MIB = 1 << 20


class Snapshots(Store):
    """DD § 17: what each review saw, and which copy an approve locked."""

    def counts(self):
        return dict(super().counts(), snapshots=self.conn.execute(
            "SELECT count(*) FROM snapshots").fetchone()[0])

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(os.path.realpath(folder.name))
        self.store = FakeStore()

    def ctx(self, *args, **kwargs):
        ctx = super().ctx(*args, **kwargs)
        return replace(ctx, store=self.store)

    def artifact(self, name, data):
        path = self.folder / name
        path.write_bytes(data)
        return "file:" + str(path)

    def request(self, *refs_, kind="DESIGN", cc=None):
        result = self.submit(draft(kind=kind, needs="review", to="v3-engine.implementer", cc=cc,
            refs=refs_))
        return result

    def approve(self, request, *refs_, verdict="approve", sender=IMPL):
        return self.submit(self.reply(request, *refs_, verdict=verdict), sender=sender)

    def reply(self, request, *refs_, verdict="approve"):
        return draft(kind="DESIGN-REVIEW", verdict=verdict, parent="#%d" % request.handle,
            to="v3-engine.planner", refs=refs_)

    def rows(self):
        return self.conn.execute("SELECT handle, relay_id, artifact, content_sha256, bytes_len, "
            "has_bytes, locked_by FROM snapshots ORDER BY handle").fetchall()


class TestApprovalStamps(Snapshots):
    def add_approval(self, approval_id, request, approver, note, at, notice):
        self.conn.execute(
            "INSERT INTO approvals (id, project_id, request_relay_id, approver_seat_id,"
            " note, at, notice_relay_id, request_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (approval_id, PROJECT, request.relay_id, approver.seat_id, note, at,
             notice.relay_id, "key-" + approval_id))

    def test_approval_for_notice(self):
        from relay_engine import queries

        ref = self.artifact("design.md", b"locked content")
        request = self.request(ref)
        approve = self.approve(request, ref)
        plain = self.submit(draft(kind="SITREP"))
        notice = self.submit(draft(kind="SITREP"))
        self.add_approval("a1", request, IMPL, "noté", 10, notice)
        actual = queries.approval_for_notice(self.conn, notice.relay_id, project_id=PROJECT)
        self.assertEqual(actual, queries.ApprovalRow(
            "a1", request.relay_id, IMPL.seat_id, "noté", 10, notice.relay_id))
        for not_notice in (approve, plain):
            with self.subTest(relay=not_notice.relay_id):
                self.assertIsNone(queries.approval_for_notice(
                    self.conn, not_notice.relay_id, project_id=PROJECT))
        self.assertIsNone(queries.approval_for_notice(self.conn, notice.relay_id, project_id=PROJECT_Q))
        self.conn.execute("UPDATE snapshots SET locked_by=?, locked_at=10, approval_id='a1'"
                          " WHERE relay_id=?", (notice.relay_id, request.relay_id))
        locked = queries.locked_snapshot(self.conn, ref[5:], project_id=PROJECT)
        self.assertEqual((locked.locked_by, locked.locked_at, locked.approval_id),
                         (notice.relay_id, 10, "a1"))

    def test_note_read_back(self):
        from relay_engine import queries

        request = self.request(self.artifact("design.md", b"design"))
        second = self.submit(draft(kind="SITREP"))
        first = self.submit(draft(kind="SITREP"))
        self.add_approval("a2", request, OTHER, "validé", 20, second)
        self.add_approval("a1", request, IMPL, "überprüft", 10, first)
        self.assertEqual(queries.approvals(self.conn, request.relay_id, project_id=PROJECT), [
            queries.ApprovalRow("a1", request.relay_id, IMPL.seat_id, "überprüft", 10,
                                first.relay_id),
            queries.ApprovalRow("a2", request.relay_id, OTHER.seat_id, "validé", 20,
                                second.relay_id),
        ])
        self.assertEqual(queries.approvals(self.conn, request.relay_id, project_id=PROJECT_Q), [])

    def test_relay_approve_unchanged(self):
        from relay_engine import queries

        ref = self.artifact("design.md", b"design")
        request = self.request(ref)
        approval = self.approve(request, ref)
        locked = queries.locked_snapshot(self.conn, ref[5:], project_id=PROJECT)
        self.assertEqual((locked.relay_id, locked.locked_by, locked.locked_at),
                         (request.relay_id, approval.relay_id, approval.created_at_ms))
        self.assertIsNone(locked.approval_id)

    def test_relay_approve_locks_for_every_approving_kind(self):
        from relay_engine import queries

        kinds = sorted(kind for kind, verdicts in header.VERDICTS.items() if "approve" in verdicts)
        self.assertEqual(kinds, ["DESIGN-REVIEW", "PLAN-REVIEW", "REVIEW"])
        for request_kind in ("DESIGN", "PLAN"):
            for review_kind in kinds:
                with self.subTest(request=request_kind, reply=review_kind):
                    ref = self.artifact(f"{request_kind}-{review_kind}.md", b"design")
                    request = self.request(ref, kind=request_kind)
                    approval = self.submit(draft(
                        kind=review_kind, verdict="approve", parent=f"#{request.handle}",
                        to=PLANNER.address, refs=(ref,)), sender=IMPL)
                    locked = queries.locked_snapshot(self.conn, ref[5:], project_id=PROJECT)
                    self.assertEqual((locked.relay_id, locked.locked_by, locked.locked_at),
                                     (request.relay_id, approval.relay_id, approval.created_at_ms))
        controls = {kind: verdicts for kind, verdicts in header.VERDICTS.items()
                    if "approve" not in verdicts}
        self.assertEqual(set(controls), {"MERGE-GATE", "LIVE-VERIFY"})
        for kind, verdicts in controls.items():
            with self.subTest(kind=kind):
                self.assertNotIn("approve", verdicts)
                ref = self.artifact(f"{kind}.md", b"design")
                request = self.request(ref)
                self.submit(draft(kind=kind, verdict=sorted(verdicts)[0],
                                  parent=f"#{request.handle}", to=PLANNER.address,
                                  refs=(ref,)), sender=IMPL)
                self.assertIsNone(queries.locked_snapshot(self.conn, ref[5:], project_id=PROJECT))


    def _stamp_state(self):
        return tuple(self.conn.execute("SELECT * FROM " + table + " ORDER BY rowid").fetchall()
                     for table in ("approvals", "relays", "bodies", "edges", "snapshots",
                                   "recipients", "refusals"))

    def _stamp_parties(self, relay_id):
        return self.conn.execute(
            "SELECT coalesce(seat_id, special), role FROM recipients "
            "WHERE relay_id = ? ORDER BY role, 1", (relay_id,)).fetchall()

    def test_stamp_locks_and_notifies(self):
        from relay_engine import stamps
        from relay_engine import queries

        refs_ = [self.artifact(name, name.encode()) for name in ("a", "b")]
        request = self.request(*refs_, cc=OTHER.address)
        ctx = self.ctx(IMPL)
        plan = stamps.stamp_prepare(self.conn, ctx, f"#{request.handle}")
        self.conn.execute("BEGIN IMMEDIATE")
        stamp = stamps.stamp_step(self.conn, ctx, plan, "looks good")
        self.assertTrue(self.conn.in_transaction)
        self.conn.commit()

        notice = self.conn.execute(
            "SELECT sender_special, kind, needs, parent_id, subject, created_at "
            "FROM relays WHERE id = ?", (stamp.notice_relay_id,)).fetchone()
        rows = queries.approvals(self.conn, request.relay_id, project_id=PROJECT)
        locked = self.conn.execute(
            "SELECT handle, locked_by, locked_at, approval_id FROM snapshots "
            "WHERE relay_id = ? ORDER BY handle", (request.relay_id,)).fetchall()
        opened = self.conn.execute(
            "SELECT opened_at, answered_by FROM recipients WHERE relay_id = ? AND seat_id = ?",
            (request.relay_id, IMPL.seat_id)).fetchone()
        edges = self.conn.execute(
            "SELECT kind, target_relay_id FROM edges WHERE from_relay_id = ?",
            (stamp.notice_relay_id,)).fetchall()
        self.assertEqual(notice, ("system", "SITREP", "none", request.relay_id,
                                  "Approved by " + IMPL.address, stamp.at_ms))
        self.assertEqual(rows, [queries.ApprovalRow(stamp.approval_id, request.relay_id,
                                                    IMPL.seat_id, "looks good", stamp.at_ms,
                                                    stamp.notice_relay_id)])
        self.assertEqual(self._stamp_parties(stamp.notice_relay_id),
                         [(OTHER.seat_id, "cc"), (PLANNER.seat_id, "to")])
        self.assertEqual(locked, [(n, stamp.notice_relay_id, stamp.at_ms, stamp.approval_id)
                                  for n in (1, 2)])
        self.assertEqual(opened, (stamp.at_ms, stamp.notice_relay_id))
        self.assertEqual(edges, [("parent", request.relay_id)])
        self.assertEqual(stamp, stamps.Stamp(stamp.approval_id, request.relay_id,
                                            stamp.notice_relay_id, (1, 2), notice[-1]))

    def test_stamp_plan_bound(self):
        from relay_engine import stamps

        request = self.request(self.artifact("work", b"draft"))
        another = self.request(self.artifact("another", b"second"))
        foreign = self.submit(draft(to=FOREIGN.address), sender=FOREIGN)
        ctx = self.ctx(IMPL)
        plan = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        other_plan = stamps.stamp_prepare(self.conn, ctx, another.relay_id)
        self.conn.execute("BEGIN IMMEDIATE")
        self.addCleanup(self.conn.rollback)
        before = self._stamp_state()
        for invalid in (None, replace(plan, project_id=PROJECT_Q),
                        replace(plan, request_relay_id="unknown"),
                        replace(plan, request_relay_id=foreign.relay_id),
                        replace(plan, project_id=PROJECT_Q, request_relay_id=foreign.relay_id)):
            with self.subTest(plan=invalid):
                actual = snapshot_outcome(lambda: stamps.stamp_step(
                    self.conn, ctx, invalid, "pass"))
                self.assertEqual(actual[0], "ValueError", actual)
                self.assertEqual(self._stamp_state(), before)
        actual = snapshot_outcome(lambda: stamps.stamp_step(
            self.conn, ctx, replace(plan, current=other_plan.current), "pass"))
        self.assertEqual(actual[0], "E-SNAPSHOT-STALE", actual)
        self.assertEqual(actual[1].cause_key,
                         errors.ERROR_VARIANTS[("E-SNAPSHOT-STALE", "stamp")].cause_key)
        self.assertEqual(self._stamp_state(), before)

    def test_second_approver_recorded(self):
        from relay_engine import stamps
        from relay_engine import queries

        request = self.submit(draft(kind="PLAN", needs="review",
                                    to=f"{IMPL.address}, {OTHER.address}",
                                    refs=(self.artifact("a", b"approval"),)))
        first_ctx, second_ctx = self.ctx(IMPL), self.ctx(OTHER)
        plan = stamps.stamp_prepare(self.conn, first_ctx, request.relay_id)
        self.conn.execute("BEGIN IMMEDIATE")
        first = stamps.stamp_step(self.conn, first_ctx, plan, "first")
        second = stamps.stamp_step(self.conn, second_ctx, plan, "second")
        before = self._stamp_state()
        again = snapshot_outcome(lambda: stamps.stamp_step(
            self.conn, self.ctx(OTHER), plan, "again"))
        self.assertEqual(again[0], "E-STAMP-REPEATED", again)
        self.assertEqual(self._stamp_state(), before)
        self.conn.commit()

        approvals = queries.approvals(self.conn, request.relay_id, project_id=PROJECT)
        self.assertEqual([(row.approver_seat_id, row.notice_relay_id) for row in approvals],
                         [(IMPL.seat_id, first.notice_relay_id),
                          (OTHER.seat_id, second.notice_relay_id)])
        self.assertEqual(first.locked_handles, (1,))
        self.assertEqual(second.locked_handles, ())
        self.assertEqual(self.rows()[0][-1], first.notice_relay_id)

    def test_stamp_shares_the_clock(self):
        from relay_engine import stamps
        from relay_engine import queries

        ref = self.artifact("clock", b"time")
        request = self.request(ref)
        ctx = replace(self.ctx(IMPL), now_ms=lambda: request.created_at_ms - 100)
        plan = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        self.conn.execute("BEGIN IMMEDIATE")
        stamp = stamps.stamp_step(self.conn, ctx, plan, "clock")
        self.conn.commit()
        approval = queries.approval_for_notice(self.conn, stamp.notice_relay_id,
                                               project_id=PROJECT)
        notice_time = self.conn.execute("SELECT created_at FROM relays WHERE id = ?",
                                        (stamp.notice_relay_id,)).fetchone()[0]
        self.assertEqual((stamp.at_ms, approval.at_ms, notice_time),
                         (request.created_at_ms + 1,) * 3)
        later_request = self.request(ref)
        later = self.approve(later_request, ref)
        locked = queries.locked_snapshot(self.conn, ref[5:], project_id=PROJECT)
        self.assertGreater(later.created_at_ms, stamp.at_ms)
        self.assertEqual((locked.locked_by, locked.locked_at, locked.approval_id),
                         (later.relay_id, later.created_at_ms, None))

    def test_stamp_request_spelling(self):
        from relay_engine import stamps

        ctx = self.ctx(IMPL)
        wrong_kind = self.submit(draft())
        request = self.request(self.artifact("spelling", b"draft"))
        before = self._stamp_state()
        for spelling in ("#", "#x", "#1a", "#+1", "# 1", "#1_0", "#１", "#0", "#01",
                         "#1000000000000000000", "#" + "9" * 40, "#1@proj", "not-a-uuid",
                         "#999999999999999999", "#999", PROJECT_Q, f"#{wrong_kind.handle}"):
            with self.subTest(spelling=spelling):
                outcome = snapshot_outcome(lambda: stamps.stamp_prepare(self.conn, ctx,
                                                                        spelling))
                self.assertEqual(outcome[0], "E-STAMP-NOT-REQUEST", outcome)
                self.assertEqual(self._stamp_state(), before)
        plan = stamps.stamp_prepare(self.conn, ctx, f"#{request.handle}")
        self.assertIsInstance(plan, stamps.StampPlan)
        self.assertEqual((plan.project_id, plan.request_relay_id), (PROJECT, request.relay_id))
        self.assertEqual(self._stamp_state(), before)

    def test_system_filing_unchanged(self):
        from relay_engine import stamps

        request = self.request(self.artifact("write", b"draft"))
        ctx = self.ctx(IMPL)
        plan = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        with self.assertRaises(RuntimeError):
            submit.file_system_relay(self.conn, ctx, draft())
        self.conn.execute("BEGIN IMMEDIATE")
        self.addCleanup(self.conn.rollback)
        stamps.stamp_step(self.conn, ctx, plan, "ok")
        before = self._stamp_state()
        with self.assertRaises(RuntimeError):
            submit.file_system_relay(self.conn, ctx, draft())
        self.assertEqual(self._stamp_state(), before)


    def test_stamp_prepare_reads_before_the_lock(self):
        from relay_engine import stamps

        clean_git_environment(self)

        file_ref = self.artifact("work", b"prepared")
        file_request = self.request(file_ref)
        repo = Repo({"d.md": "one\n"})
        self.addCleanup(repo.close)
        self.directory.checkouts["bivpak"] = repo.path
        git_request = self.request("bivpak@main:d.md")
        ctx = self.ctx(IMPL)
        transactions = []
        original = self.directory.checkout

        def checkout(repo_name):
            transactions.append(self.conn.in_transaction)
            return original(repo_name)

        with mock.patch.object(self.directory, "checkout", side_effect=checkout):
            stamps.stamp_prepare(self.conn, ctx, git_request.relay_id)
        self.assertEqual(transactions, [False])
        plan = stamps.stamp_prepare(self.conn, ctx, file_request.relay_id)
        self.assertEqual(plan.current, ((1, hashlib.sha256(b"prepared").hexdigest()),))
        Path(file_ref[5:]).write_bytes(b"changed")
        blocked = mock.Mock(spec=FakeDirectory)
        for method in ("resolve", "checkout", "has_repository"):
            getattr(blocked, method).side_effect = AssertionError(method)
        self.conn.execute("BEGIN IMMEDIATE")
        with mock.patch.object(refs, "read_file", side_effect=AssertionError("file read")):
            stamp = stamps.stamp_step(self.conn, replace(ctx, directory=blocked), plan, "ok")
        self.conn.commit()
        self.assertEqual(blocked.mock_calls, [])
        self.assertEqual(stamp.locked_handles, (1,))
        self.assertEqual(self.rows()[0][3], plan.current[0][1])

    def test_stamp_refusals(self):
        from relay_engine import stamps

        clean_git_environment(self)

        ref = self.artifact("d", b"original")
        request = self.request(ref, self.artifact("e", b"another"))
        wrong_kind = self.submit(draft(to=OTHER.address))
        no_snapshot = self.request()
        repo = Repo({"d.md": "one\n"})
        self.addCleanup(repo.close)
        self.directory.checkouts["bivpak"] = repo.path
        git_request = self.request("bivpak@main:d.md")
        repo.commit_files({"d.md": "two\n"})
        impl, other = self.ctx(IMPL), self.ctx(OTHER)
        valid = stamps.stamp_prepare(self.conn, impl, request.relay_id)
        Path(ref[5:]).write_bytes(b"changed")
        stale = stamps.stamp_prepare(self.conn, impl, request.relay_id)
        git_stale = stamps.stamp_prepare(self.conn, impl, git_request.relay_id)
        empty = stamps.stamp_prepare(self.conn, impl, no_snapshot.relay_id)
        self.conn.execute("BEGIN IMMEDIATE")
        self.addCleanup(self.conn.rollback)
        self.conn.execute("UPDATE projects SET name = 'caller-write' WHERE id = ?", (PROJECT,))

        cases = [
            (other, replace(empty, request_relay_id=wrong_kind.relay_id), "",
             "E-STAMP-NOT-REQUEST", None),
            (other, empty, "", "E-SNAPSHOT-NOT-TO", "stamp"),
            (impl, empty, "", "E-STAMP-NO-SNAPSHOT", None),
            (impl, stale, "", "E-STAMP-NOTE", None),
            (impl, stale, "ok", "E-SNAPSHOT-STALE", "stamp"),
            (impl, git_stale, "ok", "E-SNAPSHOT-STALE", "stamp"),
            (impl, replace(valid, current=valid.current[:1]), "ok",
             "E-SNAPSHOT-STALE", "stamp"),
        ] + [(impl, valid, note, "E-STAMP-NOTE", None)
             for note in ("é" * 201, "a\nb", "a\u2028b", "a\u00a0b", "a\u202eb")]

        def check(ctx, plan, note, code, variant):
            before = self._stamp_state()
            out = snapshot_outcome(lambda: stamps.stamp_step(self.conn, ctx, plan, note))
            self.assertEqual(out[0], code, out)
            spec = errors.ERRORS[code] if variant is None else errors.ERROR_VARIANTS[code, variant]
            self.assertEqual(out[1].cause_key, spec.cause_key)
            self.assertEqual(self._stamp_state(), before)
            self.assertTrue(self.conn.in_transaction)
            self.assertEqual(self.conn.execute("SELECT name FROM projects WHERE id = ?",
                                               (PROJECT,)).fetchone(), ("caller-write",))

        for ctx, plan, note, code, variant in cases:
            with self.subTest(note=note, plan=plan, code=code):
                check(ctx, plan, note, code, variant)
        passed = stamps.stamp_step(self.conn, impl, valid, "é" * 200)
        self.assertEqual(passed.locked_handles, (1, 2))
        check(impl, stale, "ok", "E-SNAPSHOT-STALE", "stamp")
        check(self.ctx(IMPL), valid, "new key", "E-STAMP-REPEATED", None)

    def test_stamp_outside_transaction(self):
        from relay_engine import stamps

        request = self.request(self.artifact("work", b"draft"))
        ctx = self.ctx(IMPL)
        plan = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        operator = self.ctx(SEATS["operator"])
        before = self._stamp_state()
        with self.assertRaises(ValueError):
            stamps.stamp_step(self.conn, ctx, plan, "ok")
        with self.assertRaises(ValueError):
            stamps.stamp_prepare(self.conn, operator, request.relay_id)
        with submit.read_guard(self.conn):
            with self.assertRaises(sqlite3.DatabaseError):
                stamps.stamp_prepare(self.conn, ctx, request.relay_id)
            with self.assertRaises(sqlite3.DatabaseError):
                stamps.stamp_step(self.conn, ctx, plan, "ok")
        self.conn.execute("BEGIN IMMEDIATE")
        self.addCleanup(self.conn.rollback)
        with self.assertRaises(ValueError):
            stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        with self.assertRaises(ValueError):
            stamps.stamp_step(self.conn, operator, plan, "ok")
        with submit._hook_frame(self.conn, ctx, "stamp_test"):
            with self.assertRaises(sqlite3.DatabaseError):
                stamps.stamp_prepare(self.conn, ctx, request.relay_id)
            with self.assertRaises(sqlite3.DatabaseError):
                stamps.stamp_step(self.conn, ctx, plan, "ok")
        self.assertEqual(self._stamp_state(), before)

    def test_stamp_notice_keeps_stored_parties(self):
        from relay_engine import stamps

        request = self.request(self.artifact("work", b"draft"),
                               cc=f"{OTHER.address}, {PLANNER.address}")
        ctx = self.ctx(IMPL)
        plan = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        self.conn.execute("UPDATE seat_occupants SET ended_at = 2 WHERE seat_id = ?",
                          (OTHER.seat_id,))
        self.conn.execute("UPDATE seats SET state = 'stood-down' WHERE id = ?", (OTHER.seat_id,))
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        with mock.patch.object(self.directory, "resolve", side_effect=AssertionError("resolve")):
            stamp = stamps.stamp_step(self.conn, ctx, plan, "ok")
        self.conn.commit()
        self.assertEqual(self._stamp_parties(stamp.notice_relay_id),
                         [(OTHER.seat_id, "cc"), (PLANNER.seat_id, "to")])


    def test_stamp_hook_in_transaction(self):
        from relay_engine import stamps

        request = self.request(self.artifact("work", b"draft"))
        observed = []

        def hook(conn, stamp, ctx):
            approval = conn.execute("SELECT notice_relay_id FROM approvals WHERE id = ?",
                                    (stamp.approval_id,)).fetchone()
            locked = conn.execute("SELECT locked_by FROM snapshots WHERE approval_id = ?",
                                  (stamp.approval_id,)).fetchone()
            notice = conn.execute("SELECT kind FROM relays WHERE id = ?",
                                  (stamp.notice_relay_id,)).fetchone()
            observed.append((conn.in_transaction, approval, locked, notice))
            observed.append(submit.file_system_relay(conn, ctx, draft(
                parent=stamp.notice_relay_id, subject="Hook relay")))

        ctx = replace(self.ctx(IMPL), after_stamp=hook)
        plan = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        self.conn.execute("BEGIN IMMEDIATE")
        stamp = stamps.stamp_step(self.conn, ctx, plan, "ok")
        self.conn.commit()
        self.assertEqual(len(observed), 2)
        self.assertEqual(observed[0], (True, (stamp.notice_relay_id,),
                                       (stamp.notice_relay_id,), ("SITREP",)))
        written = self.conn.execute("SELECT sender_special, parent_id FROM relays WHERE id = ?",
                                    (observed[1].relay_id,)).fetchone()
        self.assertEqual(written, ("system", stamp.notice_relay_id))

    def test_stamp_hook_fault_refuses(self):
        from relay_engine import stamps

        request = self.request(self.artifact("work", b"draft"))
        self.conn.execute("CREATE TABLE stamp_fixture (name TEXT PRIMARY KEY)")
        self.conn.execute("INSERT INTO stamp_fixture VALUES ('existing')")
        self.conn.commit()
        self.enterContext(mock.patch.dict(schema.TABLE_OWNERS, {"stamp_fixture": "authority"}))
        ctx = replace(self.ctx(IMPL), after_admit_writes=frozenset({"stamp_fixture"}))
        plan = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        original = errors.error_for("E-SUPERSEDED")
        pristine = self._stamp_state()

        def fails(error):
            def hook(conn, stamp, context):
                conn.execute("INSERT INTO stamp_fixture VALUES ('hook')")
                raise error
            return hook

        for failure in (RuntimeError("private detail"), original):
            with self.subTest(failure=type(failure).__name__):
                self.conn.execute("BEGIN IMMEDIATE")
                self.conn.execute("INSERT INTO stamp_fixture VALUES ('caller')")
                before = self._stamp_state()
                outcome = snapshot_outcome(lambda: stamps.stamp_step(
                    self.conn, replace(ctx, after_stamp=fails(failure)), plan, "ok"))
                if failure is original:
                    self.assertIs(outcome[1], original)
                else:
                    self.assertEqual(outcome[0], "E-STAMP-HOOK", outcome)
                    self.assertEqual(outcome[1].params["kind"], "RuntimeError")
                self.assertTrue(self.conn.in_transaction)
                self.assertEqual(self._stamp_state(), before)
                self.assertEqual(self.conn.execute("SELECT name FROM stamp_fixture ORDER BY name")
                                 .fetchall(), [("caller",), ("existing",)])
                self.conn.rollback()

        def ended(conn, stamp, context):
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT OR ROLLBACK INTO stamp_fixture VALUES ('existing')")

        self.conn.execute("BEGIN IMMEDIATE")
        outcome = snapshot_outcome(lambda: stamps.stamp_step(
            self.conn, replace(ctx, after_stamp=ended), plan, "ok"))
        self.assertEqual(outcome[0], "E-STAMP-HOOK", outcome)
        self.assertEqual(outcome[1].cause_key,
                         errors.ERROR_VARIANTS["E-STAMP-HOOK", "ended-transaction"].cause_key)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self._stamp_state(), pristine)
        self.assertEqual(self.conn.execute("SELECT name FROM stamp_fixture").fetchall(),
                         [("existing",)])

        self.conn.execute("BEGIN IMMEDIATE")
        with self.assertRaises(sqlite3.ProgrammingError):
            stamps.stamp_step(self.conn, replace(ctx, after_stamp=lambda c, s, x: c.close()),
                              plan, "ok")

    def test_stamp_hook_bounds(self):
        from relay_engine import stamps

        request = self.request(self.artifact("work", b"draft"))
        denied = []

        def hook(conn, stamp, ctx):
            for query in ("UPDATE projects SET created_at = 77", "SELECT body FROM bodies"):
                denied.append(snapshot_outcome(lambda: conn.execute(query))[0])

        ctx = replace(self.ctx(IMPL), after_stamp=hook)
        plan = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        self.conn.execute("BEGIN IMMEDIATE")
        stamps.stamp_step(self.conn, ctx, plan, "ok")
        self.conn.commit()
        self.assertEqual(denied, ["DatabaseError", "DatabaseError"])


    def test_custody_replay_without_artifact_reads(self):
        from relay_engine import stamps

        ref = self.artifact("replay", b"original")
        request = self.request(ref)
        another = self.request(self.artifact("another", b"unchanged"))
        ctx = self.ctx(IMPL, submission_key="retry")
        plan = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        another_plan = stamps.stamp_prepare(self.conn, ctx, another.relay_id)
        self.assertIsNone(stamps.stamp_replay(self.conn, ctx, request.relay_id, "ok"))
        first = stamps.stamp(self.conn, ctx, plan, "ok")
        Path(ref[5:]).write_bytes(b"changed")
        before = self._stamp_state()
        blocked = mock.Mock(spec=FakeDirectory)
        for method in ("resolve", "checkout", "has_repository"):
            getattr(blocked, method).side_effect = AssertionError(method)
        readless = replace(ctx, directory=blocked)
        with mock.patch.object(refs, "read_file", side_effect=AssertionError("file read")):
            self.assertEqual(stamps.stamp(self.conn, readless, plan, "ok"), first)
            for spelling in (request.relay_id, f"#{request.handle}"):
                self.assertEqual(stamps.stamp_replay(self.conn, readless, spelling, "ok"), first)
            for other_plan, note in ((plan, "changed"), (another_plan, "ok")):
                out = snapshot_outcome(lambda: stamps.stamp(self.conn, readless, other_plan, note))
                self.assertEqual(out[0], "E-STAMP-KEY-REUSED", out)
        self.assertEqual(blocked.mock_calls, [])
        out = snapshot_outcome(lambda: stamps.stamp(
            self.conn, replace(ctx, submission_key="second"), plan, "ok"))
        self.assertEqual(out[0], "E-STAMP-REPEATED", out)
        self.assertEqual(self._stamp_state(), before)
        self.assertFalse(self.conn.in_transaction)

    def test_custody_after_rollback_pairing(self):
        from relay_engine import stamps

        base = self.ctx(IMPL)
        def recovered(conn, ctx):
            return None
        with self.assertRaises(ValueError):
            replace(base, after_rollback=recovered)
        with self.assertRaises(ValueError):
            replace(base, after_stamp="not callable")
        ctx = replace(base, after_stamp=lambda conn, stamp, ctx: None, after_rollback=recovered)
        request = self.request(self.artifact("pair", b"draft"))
        self.assertIsInstance(stamps.stamp_prepare(self.conn, ctx, request.relay_id),
                              stamps.StampPlan)

    def test_stamp_context_is_not_for_draft_admission(self):
        hook = mock.Mock()
        recover = mock.Mock()
        ctx = replace(self.ctx(), after_stamp=hook, after_rollback=recover)
        data = draft(subject="wrong entry point")
        before = self._stamp_state()
        with self.subTest(entry="submit"):
            with self.assertRaisesRegex(ValueError, "after_stamp"):
                submit.submit(self.conn, ctx, data)
            self.assertFalse(self.conn.in_transaction)
            self.assertEqual(self._stamp_state(), before)
        with self.subTest(entry="admit_in_turn"):
            before_turn = self._stamp_state()
            self.conn.execute("BEGIN IMMEDIATE")
            self.addCleanup(self.conn.rollback)
            with self.assertRaisesRegex(ValueError, "after_stamp"):
                submit.admit_in_turn(self.conn, ctx, data, {})
            self.assertTrue(self.conn.in_transaction)
            self.assertEqual(self._stamp_state(), before_turn)
        hook.assert_not_called()
        recover.assert_not_called()

    def test_stamp_sender_checks_and_read_only_replay(self):
        from relay_engine import stamps

        request = self.request(self.artifact("checked", b"draft"))
        ctx = self.ctx(IMPL)
        plan = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        transactions, seen = [], []
        stale = errors.error_for("E-SENDER-NOT-CURRENT", reason="key_replaced")

        def check(conn):
            seen.append(transactions[-1])
            self.assertTrue(conn.in_transaction)

        def check_stale(conn):
            check(conn)
            if transactions[-1] == "BEGIN IMMEDIATE":
                raise stale

        def trace(sql):
            if sql in ("BEGIN", "BEGIN IMMEDIATE"):
                transactions.append(sql)

        self.conn.set_trace_callback(trace)
        self.addCleanup(self.conn.set_trace_callback, None)
        before = self._stamp_state()
        with self.assertRaises(errors.EngineError) as caught:
            stamps.stamp(self.conn, replace(ctx, sender_check=check_stale), plan, "ok")
        self.assertIs(caught.exception, stale)
        self.assertEqual(seen, ["BEGIN", "BEGIN IMMEDIATE"])
        self.assertEqual(self._stamp_state(), before)
        self.assertFalse(self.conn.in_transaction)
        seen.clear()
        transactions.clear()
        checked = replace(ctx, sender_check=check)
        first = stamps.stamp(self.conn, checked, plan, "ok")
        self.assertEqual(seen, ["BEGIN", "BEGIN IMMEDIATE"])
        self.assertEqual(transactions, ["BEGIN", "BEGIN IMMEDIATE"])
        seen.clear()
        transactions.clear()
        before = self._stamp_state()
        self.assertEqual(stamps.stamp(self.conn, checked, plan, "ok"), first)
        self.assertEqual(seen, ["BEGIN"])
        self.assertEqual(transactions, ["BEGIN"])
        self.assertEqual(self._stamp_state(), before)
        self.assertFalse(self.conn.in_transaction)

    def test_stamp_rule_refusal_does_not_recover(self):
        from relay_engine import stamps

        request = self.request(self.artifact("rule", b"draft"))
        hook = mock.Mock()
        recover = mock.Mock(return_value=None)
        ctx = replace(self.ctx(IMPL), after_stamp=hook, after_rollback=recover)
        plan = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        before = self._stamp_state()
        out = snapshot_outcome(lambda: stamps.stamp(self.conn, ctx, plan, ""))
        self.assertEqual(out[0], "E-STAMP-NOTE", out)
        hook.assert_not_called()
        recover.assert_not_called()
        self.assertEqual(self._stamp_state(), before)
        self.assertFalse(self.conn.in_transaction)

    def test_stamp_replay_precedes_reprepared_snapshot_staleness(self):
        from relay_engine import stamps

        ref = self.artifact("reprepared", b"original")
        request = self.request(ref)
        ctx = self.ctx(IMPL)
        plan = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        first = stamps.stamp(self.conn, ctx, plan, "ok")
        before = self._stamp_state()
        Path(ref[5:]).write_bytes(b"changed")
        refreshed = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
        self.assertNotEqual(refreshed.current, plan.current)
        self.assertEqual(stamps.stamp(self.conn, ctx, refreshed, "ok"), first)
        self.assertEqual(self._stamp_state(), before)
        self.assertFalse(self.conn.in_transaction)

    def test_stamp_committing_hook_faults_recover(self):
        from relay_engine import stamps

        request = self.request(self.artifact("hook-fault", b"draft"))
        self.conn.execute("CREATE TABLE stamp_fixture (name TEXT PRIMARY KEY)")
        self.conn.execute("INSERT INTO stamp_fixture VALUES ('existing')")
        self.conn.commit()
        self.enterContext(mock.patch.dict(schema.TABLE_OWNERS, {"stamp_fixture": "authority"}))
        original = errors.error_for("E-SUPERSEDED")

        def fails(conn, stamp, ctx):
            raise original

        def ended(conn, stamp, ctx):
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT OR ROLLBACK INTO stamp_fixture VALUES ('existing')")

        before = self._stamp_state()
        for hook, expected in ((fails, "E-SUPERSEDED"), (ended, "E-STAMP-HOOK")):
            with self.subTest(hook=hook.__name__):
                recovery = mock.Mock(return_value=None)
                ctx = replace(self.ctx(IMPL), after_stamp=hook, after_rollback=recovery,
                              after_admit_writes=frozenset({"stamp_fixture"}))
                plan = stamps.stamp_prepare(self.conn, ctx, request.relay_id)
                out = snapshot_outcome(lambda: stamps.stamp(self.conn, ctx, plan, "ok"))
                self.assertEqual(out[0], expected, out)
                if hook is fails:
                    self.assertIs(out[1], original)
                else:
                    self.assertEqual(out[1].cause_key,
                                     errors.ERROR_VARIANTS["E-STAMP-HOOK", "ended-transaction"].cause_key)
                recovery.assert_called_once()
                self.assertEqual(self._stamp_state()[:-1], before[:-1])
                self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("SELECT code FROM refusals ORDER BY id").fetchall(),
                         [("E-SUPERSEDED",), ("E-STAMP-HOOK",)])


    def test_custody_recording_hook_commits_the_token(self):
        from relay_engine import stamps
        from relay_engine import approval_seal, approvals
        from relay_engine.tests.records_support import RecordsStore

        store = RecordsStore()
        self.addCleanup(store.doCleanups)
        store.setUp()
        conn = store.conn
        ref = self.artifact("custody-token", b"draft")
        request = submit.submit(conn, store.ctx(), draft(kind="DESIGN",
            needs="review", to=IMPL.address, refs=(ref,)))
        chain = approval_seal.current_chain(PROJECT)
        made = []
        def hook(c, stamp, ctx):
            approvals.record(c, PROJECT, "slip-revoked", {"slip_id": "stamp-fixture"},
                             custody=ctx.hook_state)
            made.append((ctx.hook_state, ctx.hook_state.token))
        ctx = replace(store.ctx(IMPL), after_stamp=hook,
                      after_admit_writes=frozenset({"authority_events"}))
        plan = stamps.stamp_prepare(conn, ctx, request.relay_id)
        with (mock.patch.object(approvals, "commit", wraps=approvals.commit) as commit,
              mock.patch.object(approvals, "end_turn", wraps=approvals.end_turn) as ended):
            stamp = stamps.stamp(conn, ctx, plan, "record")
        holder, token = made[0]
        self.assertIsInstance(token, approvals.AttemptToken)
        commit.assert_called_once_with(conn, transaction=token)
        ended.assert_called_once_with(holder, "committed")
        self.assertEqual([e.kind for e in approvals.events_after(conn, PROJECT, chain, -1)],
                         ["chain-start", "slip-revoked"])
        self.assertEqual(stamps.stamp_replay(conn, ctx, request.relay_id, "record"), stamp)

        with (mock.patch.object(approvals, "end_turn", wraps=approvals.end_turn) as ended,
              mock.patch.object(approvals, "commit", wraps=approvals.commit) as commit):
            refused = snapshot_outcome(lambda: stamps.stamp(
                conn, replace(ctx, submission_key="new-attempt"), plan, "record"))
        self.assertEqual(refused[0], "E-STAMP-REPEATED", refused)
        self.assertEqual(len(made), 1)
        commit.assert_not_called()
        refused_holder, outcome = ended.call_args.args
        self.assertIsNone(refused_holder.token)
        ended.assert_called_once_with(refused_holder, "discarded")
        self.assertEqual(outcome, "discarded")

    def test_stamp_resolves_stored_commit_with_recording_token(self):
        from relay_engine import approval_seal, approvals, stamps
        from relay_engine.tests.records_support import RecordsStore

        store = RecordsStore()
        self.addCleanup(store.doCleanups)
        store.setUp()
        conn = store.conn
        request = submit.submit(conn, store.ctx(), draft(
            kind="DESIGN", needs="review", to=IMPL.address,
            refs=(self.artifact("ambiguous-custody", b"draft"),)))
        tokens = []

        def hook(c, stamp, ctx):
            approvals.record(c, PROJECT, "slip-revoked", {"slip_id": "stamp-fixture"},
                             custody=ctx.hook_state)
            tokens.append(ctx.hook_state.token)

        execute = approvals._execute

        def lose_commit_reply(c, sql, *args):
            result = execute(c, sql, *args)
            if c is conn and sql == "COMMIT":
                error = sqlite3.OperationalError("fixture lost the commit reply")
                error.sqlite_errorcode = sqlite3.SQLITE_IOERR
                raise error
            return result

        recovery = mock.Mock(return_value=None)
        ctx = replace(store.ctx(IMPL), after_stamp=hook, after_rollback=recovery,
                      after_admit_writes=frozenset({"authority_events"}))
        plan = stamps.stamp_prepare(conn, ctx, request.relay_id)
        with (mock.patch.object(approvals, "_execute", side_effect=lose_commit_reply),
              mock.patch.object(approvals, "resolve_commit_raised",
                                wraps=approvals.resolve_commit_raised) as resolve):
            stamp = stamps.stamp(conn, ctx, plan, "recorded")
        self.assertEqual(len(tokens), 1)
        self.assertIsInstance(tokens[0], approvals.AttemptToken)
        resolve.assert_called_once_with(conn, tokens[0])
        recovery.assert_not_called()
        self.assertEqual(stamps.stamp_replay(conn, ctx, request.relay_id, "recorded"), stamp)
        chain = approval_seal.current_chain(PROJECT)
        self.assertEqual([event.kind for event in approvals.events_after(conn, PROJECT, chain, -1)],
                         ["chain-start", "slip-revoked"])
        self.assertFalse(conn.in_transaction)

    def test_custody_fault_paths(self):
        from relay_engine import stamps
        from relay_engine import approvals

        for fault, recovery, expected in (
                ("hook", False, "E-STAMP-HOOK"), ("hook", True, "E-STAMP-HOOK"),
                ("refused", False, "E-STAMP-HOOK"), ("refused", True, "E-STAMP-HOOK"),
                ("commit", False, "OperationalError"), ("commit", True, "E-STAMP-COMMIT"),
                ("busy", True, "E-STAMP-COMMIT"),
                ("closed", False, "ProgrammingError"), ("closed", True, "E-STAMP-UNKNOWN"),
                ("stored", True, "ok"), ("recover-hook", True, "E-STAMP-UNKNOWN"),
                ("busy-recover-hook", True, "E-STAMP-UNKNOWN"),
                ("recover-commit", True, "E-STAMP-UNKNOWN")):
            with self.subTest(fault=fault, recovery=recovery):
                path = self.folder / f"{fault}-{recovery}.sqlite"
                conn = sqlite3.connect(path, factory=OutcomeConnection)
                with contextlib.closing(conn):
                    conn.configure()
                    conn.execute("PRAGMA foreign_keys=ON")
                    schema.init_v3(conn)
                    platform_rows(conn)
                    request = submit.submit(conn, self.ctx(), draft(
                        kind="DESIGN", needs="review", to=IMPL.address,
                        refs=(self.artifact("custody", b"test"),)))
                    seen, rollback = [], []
                    def hook(c, stamp, ctx):
                        seen.append((stamp, ctx.hook_state))
                        if fault in ("hook", "recover-hook"):
                            raise RuntimeError("hook refused")
                        if fault == "closed":
                            c.close()
                    def recover(c, ctx):
                        rollback.append(c.in_transaction)
                        if fault in ("recover-hook", "busy-recover-hook"):
                            raise RuntimeError("recovery refused")
                        return "already-voided"
                    ctx = replace(self.ctx(IMPL), after_stamp=hook,
                                  after_rollback=recover if recovery else None)
                    plan = stamps.stamp_prepare(conn, ctx, request.relay_id)
                    sql_error = sqlite3.OperationalError("injected commit fault")
                    sql_error.sqlite_errorcode = (sqlite3.SQLITE_BUSY
                                                  if fault in ("busy", "busy-recover-hook")
                                                  else sqlite3.SQLITE_IOERR)
                    if fault in ("commit", "busy", "stored", "recover-commit", "busy-recover-hook"):
                        failure = [("COMMIT", 1, fault == "stored", sql_error)]
                        if fault == "recover-commit":
                            failure.append(("COMMIT", 2, False, sql_error))
                        conn.configure(failure)
                    commit = approvals.commit
                    def inject_refusal(c, **kwargs):
                        if inject_refusal.first:
                            inject_refusal.first = False
                            raise approvals.CommitRefused("fixture-refused")
                        return commit(c, **kwargs)
                    inject_refusal.first = True
                    injection = (mock.patch.object(approvals, "commit", side_effect=inject_refusal)
                                 if fault == "refused" else contextlib.nullcontext())
                    with injection, mock.patch.object(approvals, "end_turn",
                                                       wraps=approvals.end_turn) as end:
                        out = snapshot_outcome(lambda: stamps.stamp(conn, ctx, plan, "note"))
                    self.assertEqual(out[0], expected, out)
                    self.assertEqual(len(seen), 1)
                    self.assertIsNotNone(seen[0][1])
                    end.assert_called_once_with(seen[0][1], "committed" if fault == "stored"
                                                else "discarded")
                    if fault == "stored":
                        self.assertEqual(out[1], seen[0][0])
                    recover_called = recovery and fault not in ("closed", "stored")
                    self.assertEqual(rollback, [True] if recover_called else [])
                    with contextlib.closing(sqlite3.connect(path)) as durable:
                        marks = durable.execute(
                            "SELECT code, draft_sha256 FROM refusals ORDER BY id").fetchall()
                        committed = durable.execute(
                            "SELECT notice_relay_id FROM approvals").fetchall()
                        counts = tuple(durable.execute(query).fetchone()[0] for query in (
                            "SELECT count(*) FROM relays",
                            "SELECT count(*) FROM snapshots WHERE locked_by IS NOT NULL",
                            "SELECT count(*) FROM recipients WHERE answered_by IS NOT NULL"))
                    if fault == "stored":
                        self.assertEqual(committed, [(out[1].notice_relay_id,)])
                        self.assertEqual(counts, (2, 1, 1))
                    else:
                        self.assertEqual(committed, [])
                        self.assertEqual(counts, (1, 0, 0))
                    recovered = recover_called and fault not in (
                        "recover-hook", "busy-recover-hook", "recover-commit")
                    if recovered:
                        self.assertEqual(len(marks), 1)
                        self.assertEqual(marks[0][0], expected)
                        parts = (request.relay_id.encode(), b"note", ctx.submission_key.encode())
                        digest = hashlib.sha256(b"".join(
                            len(part).to_bytes(4, "big") + part for part in parts)).hexdigest()
                        self.assertEqual(marks[0][1], digest)
                        self.assertEqual(out[1].reservation, "undone-with-notice")
                        self.assertEqual(
                            out[1].as_dict()["reservation_note"],
                            f"the reservation made by stamp hook {submit._hook_name(hook)} "
                            "was undone by another writer, "
                            "and the operator was told")
                    else:
                        self.assertEqual(marks, [])
                    if expected == "E-STAMP-UNKNOWN":
                        variant = "commit-unconfirmed" if fault == "recover-commit" else None
                        spec = (errors.ERROR_VARIANTS[expected, variant] if variant
                                else errors.ERRORS[expected])
                        self.assertEqual(out[1].cause_key, spec.cause_key)
                    if expected == "E-STAMP-COMMIT":
                        self.assertEqual(out[1].cause_key, errors.ERRORS[expected].cause_key)
                    if fault == "recover-commit":
                        self.assertEqual(conn.operations.get("COMMIT"), 2)


class TestSnapshots(Snapshots):
    def test_snapshot_on_review_request(self):
        ref = self.artifact("design.md", b"# design\nline\n")
        first = self.request(ref, kind="PLAN")
        sha = hashlib.sha256(b"# design\nline\n").hexdigest()
        self.assertEqual(self.rows(), [(1, first.relay_id, ref[5:], sha, 14, 1, None)])
        self.assertEqual(self.store.get(sha), b"# design\nline\n")
        self.request(ref, kind="DESIGN")
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.store.puts, 1)
        for kind, needs in [("SITREP", "none"), ("DESIGN", "act"), ("AUDIT", "review")]:
            self.submit(draft(kind=kind, needs=needs, refs=(ref,)))
            self.assertEqual(len(self.rows()), 2)

    def test_lock_marks_latest_approved(self):
        ref = self.artifact("d.md", b"v1\n")
        request = self.request(ref, cc="v3-other.planner")
        self.refused("E-SNAPSHOT-NOT-TO", self.reply(request, ref), sender=OTHER)
        self.refused("E-SNAPSHOT-NO-REF", self.reply(request), sender=IMPL)
        Path(ref[5:]).write_bytes(b"v2\n")
        self.refused("E-SNAPSHOT-STALE", self.reply(request, ref), sender=IMPL)
        Path(ref[5:]).write_bytes(b"v1\n")
        reply = self.approve(request, ref)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0][6], reply.relay_id)
        self.assertEqual(self.conn.execute("SELECT locked_at FROM snapshots").fetchone(), (
            reply.created_at_ms,))
        self.approve(request, ref)
        self.assertEqual(self.rows()[0][6], reply.relay_id)

    def test_lock_per_artifact(self):
        a = self.artifact("a.md", b"a\n")
        b = self.artifact("b.md", b"b\n")
        request = self.request(a, b)
        reply = self.approve(request, a)
        self.assertEqual([r[6] for r in self.rows()], [reply.relay_id, None])
        second = self.request(a, b)
        Path(b[5:]).write_bytes(b"changed")
        self.refused("E-SNAPSHOT-STALE", self.reply(second, a, b), sender=IMPL)
        self.assertEqual([r[6] for r in self.rows()], [reply.relay_id, None, None, None])

    def test_hook_sees_own_lock(self):
        from relay_engine import queries
        ref = self.artifact("a.md", b"a\n")
        request = self.request(ref)
        seen = []

        def hook(conn, admitted, data, ctx):
            seen.append(queries.locked_snapshot(conn, ref[5:], project_id=PROJECT))
        result = snapshot_outcome(lambda: submit.submit(self.conn, replace(self.ctx(IMPL),
            after_admit=hook), self.reply(request, ref)))
        self.assertEqual(result[0], "ok", result)
        self.assertIsNotNone(seen[0])
        self.assertEqual(seen[0].locked_by, result[1].relay_id)
        second = self.request(ref)
        before = self.conn.execute("SELECT * FROM snapshots").fetchall()

        def failing(conn, admitted, data, ctx):
            hook(conn, admitted, data, ctx)
            raise RuntimeError("fixture")
        result = snapshot_outcome(lambda: submit.submit(self.conn, replace(self.ctx(IMPL),
            after_admit=failing), self.reply(second, ref)))
        self.assertEqual(result[0], "E-ADMISSION-HOOK", result)
        self.assertIn("RuntimeError", result[1].cause)
        self.assertIsNotNone(seen[-1])
        self.assertEqual(self.conn.execute("SELECT * FROM snapshots").fetchall(), before)
        self.assertIsNone(self.conn.execute("SELECT id FROM relays WHERE id=?", (seen[-1].locked_by,
            )).fetchone())

    def test_replayed_approve_locks_nothing(self):
        ref = self.artifact("a.md", b"a")
        request = self.request(ref)
        calls = []
        ctx = replace(self.ctx(IMPL), after_admit=lambda *a: calls.append(1))
        data = self.reply(request, ref)
        reply = submit.submit(self.conn, ctx, data)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0][6], reply.relay_id)
        before = self.conn.execute("SELECT * FROM snapshots").fetchall()
        self.assertEqual(submit.submit(self.conn, ctx, data), reply)
        self.assertEqual(self.conn.execute("SELECT * FROM snapshots").fetchall(), before)
        self.assertEqual(calls, [1])

    def test_snapshot_without_store_is_digest_only(self):
        ref = self.artifact("a.md", b"a")
        stored = self.request(ref)
        self.approve(stored, ref)
        self.store = None
        bare = self.request(ref)
        self.approve(bare, ref)
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual([r[3] for r in self.rows()], [hashlib.sha256(b"a").hexdigest()] * 2)
        self.assertEqual([r[5] for r in self.rows()], [1, 0])
        self.assertTrue(all((r[6] for r in self.rows())))

    def test_large_file_snapshot_digest_only(self):
        big = b"x" * (MIB + 1)
        ref = self.artifact("big", big)
        self.request(ref)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0][3:6], (hashlib.sha256(big).hexdigest(), len(big), 0))
        self.assertEqual(self.store.puts, 0)
        self.request(self.artifact("exact", b"y" * MIB))
        self.assertEqual(self.rows()[1][5], 1)
        self.assertEqual(self.store.puts, 1)

    def test_non_approve_replies_lock_nothing(self):
        ref = self.artifact("non-approve", b"same")
        request = self.request(ref)
        self.assertEqual(len(self.rows()), 1)
        for data in (self.reply(request, ref, verdict="must-revise"), draft(parent="#" + str(
            request.handle), refs=(ref,))):
            result = snapshot_outcome(lambda: self.submit(data, sender=IMPL))
            self.assertEqual(result[0], "ok", result)
            self.assertTrue(all((row[6] is None for row in self.rows())))

    def test_approve_with_unsnapshotted_ref_locks(self):
        # Breaks: refusing an extra cited artifact that has no request snapshot.
        a = self.artifact("snapshotted", b"a")
        other = self.artifact("not-snapshotted", b"other")
        request = self.request(a)
        result = snapshot_outcome(lambda: self.approve(request, a, other))
        self.assertEqual(result[0], "ok", result)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0][6], result[1].relay_id)

    def test_unsnapshotted_first_citation_keeps_checking(self):
        # Breaks: stopping the stale check at a cited artifact the request never snapshotted.
        a = self.artifact("keeps-checking", b"a\n")
        request = self.request(a)
        Path(a[5:]).write_bytes(b"changed\n")
        other = self.artifact("never-cited", b"other\n")
        data = self.reply(request, other, a)
        stale = [number for number, text in enumerate(data.split(b"\n"), 1)
                 if text.startswith(b"REF: ")][1]
        self.refused("E-SNAPSHOT-STALE", data, sender=IMPL, line=stale)
        self.assertEqual(len(self.rows()), 1)
        self.assertIsNone(self.rows()[0][6])

    def test_not_to_precedes_no_ref(self):
        # Breaks: testing missing references before the approver's TO membership.
        ref = self.artifact("not-to", b"same")
        request = self.request(ref, cc=OTHER.address)
        self.refused("E-SNAPSHOT-NOT-TO", self.reply(request), sender=OTHER)
        self.assertEqual(len(self.rows()), 1)
        self.assertIsNone(self.rows()[0][6])

    def test_store_wrong_key_refuses(self):
        # Breaks: accepting a store key different from the captured bytes' SHA256.
        ref = self.artifact("wrong-key", b"same")
        before = self.counts()
        refusals = self.conn.execute("SELECT * FROM refusals").fetchall()
        with mock.patch.object(self.store, "put", return_value="0" * 64):
            result = snapshot_outcome(lambda: self.request(ref))
        self.assertEqual(result[0], "ValueError", result)
        self.assertEqual(self.counts(), before)
        self.assertEqual(self.conn.execute("SELECT * FROM refusals").fetchall(), refusals)
        self.assertFalse(self.conn.in_transaction)

    def test_store_dedupe_by_store(self):
        from relay_engine import queries
        ref = self.artifact("dedupe", b"same")
        first_store = self.store
        self.store = None
        self.request(ref)
        self.store = first_store
        self.request(ref)
        self.assertEqual(first_store.puts, 1)
        out = self.folder / "dedupe-copy"
        result = snapshot_outcome(lambda: queries.write_snapshot(self.conn, 2, out, first_store,
            project_id=PROJECT))
        self.assertEqual(result[0], "ok", result)
        self.assertEqual(out.read_bytes(), b"same")
        self.request(ref)
        self.assertEqual(first_store.puts, 1)
        second_store = FakeStore()
        self.store = second_store
        self.request(ref)
        self.request(ref)
        self.assertEqual(second_store.puts, 1)
        result = snapshot_outcome(lambda: queries.write_snapshot(self.conn, 4, out, second_store, True,
            project_id=PROJECT))
        self.assertEqual(result[0], "ok", result)
        self.assertEqual(out.read_bytes(), b"same")

    def test_resolve_keeps_bytes_only_for_snapshots(self):
        ref = self.artifact("keep", b"bytes")
        keeps = []
        original = refs.read_file

        def read(path, keep):
            keeps.append(keep)
            return original(path, keep)
        with mock.patch.object(refs, "read_file", side_effect=read):
            result = snapshot_outcome(lambda: self.submit(draft(refs=(ref,))))
            self.assertEqual(result[0], "ok", result)
            result = snapshot_outcome(lambda: self.request(ref, kind="PLAN"))
            self.assertEqual(result[0], "ok", result)
        self.assertEqual(keeps, [0, submit.SNAPSHOT_BYTES_MAX])


class GitSnapshots(Snapshots, GitStore):
    def repository(self):
        repo = Repo({"d.md": "one\n"})
        self.addCleanup(repo.close)
        self.directory.checkouts["bivpak"] = repo.path
        return repo


class TestGitSnapshots(GitSnapshots):
    def test_stale_second_citation_refuses(self):
        # Breaks: comparing only the first citation of each snapshotted artifact.
        repo = self.repository()
        one = git(repo.path, "rev-parse", "HEAD")
        original = "bivpak@" + one + ":d.md"
        request = self.request(original)
        repo.commit_files({"d.md": "two\n"})
        self.refused("E-SNAPSHOT-STALE", self.reply(request, original,
            "bivpak@main:d.md"), sender=IMPL)
        self.assertEqual(len(self.rows()), 1)
        self.assertIsNone(self.rows()[0][6])

    def test_stale_first_citation_refuses(self):
        # Breaks: comparing only the last citation of each snapshotted artifact.
        repo = self.repository()
        one = git(repo.path, "rev-parse", "HEAD")
        original = "bivpak@" + one + ":d.md"
        request = self.request(original)
        repo.commit_files({"d.md": "two\n"})
        data = self.reply(request, "bivpak@main:d.md", original)
        stale = [number for number, text in enumerate(data.split(b"\n"), 1)
                 if text.startswith(b"REF: ")][0]
        self.refused("E-SNAPSHOT-STALE", data, sender=IMPL, line=stale)
        self.assertEqual(len(self.rows()), 1)
        self.assertIsNone(self.rows()[0][6])

    def test_git_snapshot_identity(self):
        repo = self.repository()
        try:
            request = self.request("bivpak@main:d.md")
        except Exception as exc:
            request = exc
        self.assertIsInstance(request, submit.Admitted)
        self.assertEqual(self.rows(), [(1, request.relay_id, "repo-1:d.md", hashlib.sha256(
            b"one\n").hexdigest(), 4, 0, None)])
        blob = git(repo.path, "rev-parse", "main:d.md")
        self.assertNotEqual(self.rows()[0][3], blob)
        self.assertEqual(self.store.puts, 0)

    def test_git_lock_and_changed_blob(self):
        repo = self.repository()
        request = self.request("bivpak@main:d.md")
        commit = git(repo.path, "rev-parse", "HEAD")
        repo.commit_files({"d.md": "two\n"})
        self.refused("E-SNAPSHOT-STALE", self.reply(request, "bivpak@main:d.md"), sender=IMPL)
        reply = self.approve(request, "bivpak@" + commit + ":d.md")
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0][6], reply.relay_id)

    def test_lock_matches_each_snapshot(self):
        repo = self.repository()
        one = git(repo.path, "rev-parse", "HEAD")
        repo.commit_files({"d.md": "two\n"})
        two = git(repo.path, "rev-parse", "HEAD")
        a, b = ("bivpak@" + one + ":d.md", "bivpak@" + two + ":d.md")
        result = snapshot_outcome(lambda: self.request(a, b))
        self.assertEqual(result[0], "ok", result)
        request = result[1]
        result = snapshot_outcome(lambda: self.approve(request, a))
        self.assertEqual(result[0], "ok", result)
        self.assertEqual([row[6] for row in self.rows()], [result[1].relay_id, None])
        result = snapshot_outcome(lambda: self.request(a, b))
        self.assertEqual(result[0], "ok", result)
        second = result[1]
        result = snapshot_outcome(lambda: self.approve(second, a, b))
        self.assertEqual(result[0], "ok", result)
        self.assertEqual([row[6] for row in self.rows()][2:], [result[1].relay_id] * 2)
        repo.commit_files({"d.md": "three\n"})
        result = snapshot_outcome(lambda: self.request(a, b))
        self.assertEqual(result[0], "ok", result)
        self.refused("E-SNAPSHOT-STALE", self.reply(result[1], "bivpak@main:d.md"), sender=IMPL)

BODY_READS = ("SELECT body FROM bodies", "SELECT count(*) FROM bodies",
    "SELECT EXISTS(SELECT 1 FROM bodies)", "SELECT 1 FROM bodies",
    "SELECT r.id FROM relays r JOIN bodies b ON b.relay_id=r.id")


class TestHookReadDenials(Store):
    def context(self, hook, denied=None):
        ctx = replace(self.ctx(), after_admit=hook)
        if denied is not None:
            ctx = replace(ctx, after_admit_reads_denied=denied)
        return ctx

    def test_hook_body_read_denied(self):
        for sql in BODY_READS:
            with self.subTest(sql=sql):
                before = self.counts()
                result = snapshot_outcome(lambda: submit.submit(self.conn, self.context(lambda c,
                    *_: c.execute(sql).fetchall(), frozenset({"bodies"})), draft()))[0]
                self.assertEqual(result, "E-ADMISSION-HOOK")
                after = self.counts()
                self.assertEqual(after.pop("refusals"), before.pop("refusals") + 1)
                self.assertEqual(after, before)

    def test_hook_reads_allowed_tables(self):
        seen = []

        def hook(c, a, d, x):
            for table in ("relays", "edges", "findings", "snapshots"):
                seen.append(c.execute("SELECT count(*) FROM " + table).fetchone()[0])
        self.assertIsInstance(snapshot_outcome(lambda: submit.submit(self.conn, self.context(hook,
            frozenset({"bodies"})), draft()))[1], submit.Admitted)
        self.assertEqual(seen, [1, 0, 0, 0])

    def test_hook_read_denied_default(self):
        ctx = self.context(lambda c, *_: c.execute("SELECT count(*) FROM bodies").fetchone())
        self.assertEqual(snapshot_outcome(lambda: submit.submit(self.conn, ctx, draft()))[0],
            "E-ADMISSION-HOOK")

    def test_hook_read_denied_validation(self):
        self.assertIn("after_admit_reads_denied", submit.SubmitContext.__dataclass_fields__)
        for value in (set(), ["bodies"], "bodies", frozenset({"unknown"}), frozenset({1})):
            with self.subTest(value=value), self.assertRaises(ValueError):
                replace(self.ctx(), after_admit_reads_denied=value)
        for table in schema.TABLE_OWNERS:
            self.assertEqual(replace(self.ctx(), after_admit_reads_denied=frozenset({
                table})).after_admit_reads_denied, frozenset({table}))

    def test_system_filing_under_body_denial(self):
        seen = []

        def hook(c, a, d, x):
            seen.append(submit.file_system_relay(c, x, draft(bundle="system")))
            try:
                c.execute("SELECT 1 FROM bodies").fetchall()
                seen.append("body allowed")
            except sqlite3.DatabaseError:
                seen.append("body denied")
        result = snapshot_outcome(lambda: submit.submit(self.conn, self.context(hook, frozenset({
            "bodies"})), draft()))[1]
        self.assertIsInstance(result, submit.Admitted)
        self.assertEqual(len(seen), 2)
        self.assertIsInstance(seen[0], submit.Admitted)
        self.assertEqual(seen[1], "body denied")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM relays").fetchone(), (2,))


class TestReadGuard(Store):
    def setUp(self):
        super().setUp()
        self.conn.execute("CREATE TABLE fixture_guard (value TEXT)")
        self.conn.commit()
        patch = mock.patch.dict(schema.TABLE_OWNERS, {"fixture_guard": "authority"})
        patch.start()
        self.addCleanup(patch.stop)

    def body_denied(self):
        for sql in BODY_READS:
            result = snapshot_outcome(lambda: self.conn.execute(sql).fetchall())
            self.assertNotEqual(result[0], "ok", sql)
            self.assertIsInstance(result[1], sqlite3.DatabaseError)

    def test_read_guard_denies_bodies(self):
        self.submit(draft())
        with submit.read_guard(self.conn):
            self.body_denied()
            for table in ("relays", "edges", "snapshots"):
                self.conn.execute("SELECT count(*) FROM " + table).fetchone()
            self.conn.execute("INSERT INTO fixture_guard VALUES ('owned')")
        self.assertEqual(self.conn.execute("SELECT * FROM fixture_guard").fetchall(), [("owned",)])

    def test_read_guard_restores(self):
        self.submit(draft())
        with submit.read_guard(self.conn):
            self.body_denied()
        normal = snapshot_outcome(lambda: self.conn.execute("SELECT body FROM bodies").fetchall())
        self.assertEqual(normal, ("ok", [(b"body\n",)]))
        marker = RuntimeError("fixture marker")
        caught = None
        try:
            with submit.read_guard(self.conn):
                raise marker
        except RuntimeError as exc:
            caught = exc
        self.assertIs(caught, marker)
        self.assertIsNone(caught.__cause__)
        self.assertIsNone(caught.__context__)
        result = snapshot_outcome(lambda: self.conn.execute("SELECT count(*) FROM bodies").fetchone())
        self.assertEqual(result, ("ok", (1,)))
        self.assertEqual(submit._READ_GUARDS, {})

    def test_read_guard_cached_statement(self):
        self.submit(draft())
        sql = "SELECT body FROM bodies"
        self.assertEqual(self.conn.execute(sql).fetchall(), [(b"body\n",)])
        with submit.read_guard(self.conn):
            result = snapshot_outcome(lambda: self.conn.execute(sql).fetchall())
            self.assertNotEqual(result[0], "ok")
            self.assertIsInstance(result[1], sqlite3.DatabaseError)

    def test_read_guard_nested(self):
        self.submit(draft())
        with submit.read_guard(self.conn):
            with submit.read_guard(self.conn, frozenset()):
                self.body_denied()
            with submit.read_guard(self.conn, frozenset({"relays"})):
                self.body_denied()
                result = snapshot_outcome(lambda: self.conn.execute("SELECT 1 FROM relays").fetchall())
                self.assertNotEqual(result[0], "ok")
                self.assertIsInstance(result[1], sqlite3.DatabaseError)
            self.assertEqual(self.conn.execute("SELECT count(*) FROM relays").fetchone(), (1,))
            self.body_denied()
        self.assertEqual(submit._READ_GUARDS, {})

    def test_read_guard_inside_hook(self):
        observed = []

        def hook(c, a, d, x):
            with submit.read_guard(c, frozenset({"bodies"})):
                c.execute("INSERT INTO fixture_guard VALUES ('owned')")
                c.execute("SELECT count(*) FROM snapshots").fetchone()
                try:
                    c.execute("DELETE FROM relays WHERE id='no-such-relay'")
                    observed.append("write allowed")
                except sqlite3.DatabaseError:
                    observed.append("write denied")
        ctx = replace(self.ctx(), after_admit=hook, after_admit_writes=frozenset({"fixture_guard"}))
        result = snapshot_outcome(lambda: submit.submit(self.conn, ctx, draft()))
        self.assertEqual(result[0], "ok", result)
        self.assertEqual(observed, ["write denied"])
        self.assertEqual(self.conn.execute("SELECT * FROM fixture_guard").fetchall(), [("owned",)])

        def too_much(c, a, d, x):
            try:
                with submit.read_guard(c, frozenset({"bodies", "relays"})):
                    pass
            except RuntimeError as exc:
                observed.append(str(exc))
                raise
        ctx = replace(self.ctx(), after_admit=too_much)
        result = snapshot_outcome(lambda: submit.submit(self.conn, ctx, draft()))
        self.assertNotEqual(result[0], "ok")
        self.assertIsInstance(result[1], errors.EngineError)
        self.assertEqual(result[1].code, "E-ADMISSION-HOOK")
        self.assertIn("RuntimeError", result[1].cause)
        self.assertEqual(observed[-1],
            "a read guard inside a hook cannot deny more than the hook's own read denials")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM relays").fetchone(), (1,))
        observed.clear()

        def own_subset(c, a, d, x):
            with submit.read_guard(c, frozenset({"edges"})):
                observed.append(c.execute("SELECT count(*) FROM snapshots").fetchone())
        ctx = replace(self.ctx(), after_admit=own_subset, after_admit_reads_denied=frozenset({"bodies",
            "edges"}))
        result = snapshot_outcome(lambda: submit.submit(self.conn, ctx, draft()))
        self.assertEqual(result[0], "ok", result)
        self.assertEqual(observed, [(0,)])

        def foreign_superset(c, a, d, x):
            with submit.read_guard(c, frozenset({"relays"})):
                pass
        ctx = replace(self.ctx(), after_admit=foreign_superset, after_admit_reads_denied=frozenset({
            "bodies", "edges"}))
        result = snapshot_outcome(lambda: submit.submit(self.conn, ctx, draft()))
        self.assertEqual(result[0], "E-ADMISSION-HOOK", result)
        self.assertEqual(result[1].code, "E-ADMISSION-HOOK")
        self.assertIn("RuntimeError", result[1].cause)

    def test_submit_refused_inside_read_guard(self):
        before = self.counts()
        with submit.read_guard(self.conn):
            result = snapshot_outcome(lambda: self.submit(draft()))
            self.assertNotEqual(result[0], "ok")
            self.assertIsInstance(result[1], sqlite3.DatabaseError)
            self.assertEqual(str(result[1]), "admission is not allowed during a read guard")
            self.body_denied()
        self.assertEqual(self.counts(), before)
        self.assertEqual(submit._READ_GUARDS, {})

    def test_read_guard_closed_connection(self):
        for raises in (False, True):
            conn = sqlite3.connect(":memory:")
            self.addCleanup(conn.close)
            marker = RuntimeError("fixture close")

            def block():
                with submit.read_guard(conn):
                    conn.close()
                    if raises:
                        raise marker
            result = snapshot_outcome(block)
            if raises:
                self.assertEqual(result[0], "RuntimeError")
                self.assertIs(result[1], marker)
                self.assertIsNone(result[1].__context__)
                self.assertIsNone(result[1].__cause__)
            else:
                self.assertEqual(result, ("ok", None))
            self.assertEqual(submit._READ_GUARDS, {})

    def test_read_guard_validation(self):
        guard = submit.read_guard
        for denied in (set(), ["bodies"], "bodies", frozenset({"unknown"}), frozenset({1})):
            with self.subTest(denied=denied), self.assertRaises(ValueError):
                with guard(self.conn, denied):
                    pass
        self.assertEqual(submit._READ_GUARDS, {})



class OutcomeConnection(sqlite3.Connection):
    """Real transactions, with one-shot failures at the engine's SQL boundary."""

    def configure(self, failures=()):
        self.failures = list(failures)
        self.operations = {}
        self.reservations = None
        self.events = []

    def execute(self, sql, parameters=()):
        key = sql.strip().upper()
        self.operations[key] = self.operations.get(key, 0) + 1
        self.events.append(key)
        failure = next((f for f in self.failures
                        if f[0] == key and f[1] == self.operations[key]), None)
        if failure is not None and not failure[2]:
            raise failure[3]
        result = super().execute(sql, parameters)
        if key == "COMMIT" and self.reservations is not None:
            self.reservations.publish(self)
        if failure is not None:
            raise failure[3]
        return result


class OutcomeReservations:
    """External reservations released only by durable rows in the owned table."""

    def __init__(self):
        self.open = {}
        self.hooks = []
        self.voids = 0
        self.answer = "voided"
        self.mode = "engine"
        self.void_mode = "normal"
        self.interrupt = KeyboardInterrupt("fixture interrupt")

    def publish(self, conn):
        for number, in conn.execute("SELECT number FROM outcome_owned WHERE state='void'"):
            self.open.pop(number, None)

    def release(self, conn):
        for number in self.open:
            conn.execute("INSERT OR REPLACE INTO outcome_owned VALUES (?, 'void')", (number,))

    def hook(self, conn, admitted, data, ctx):
        # A resubmission closes the previous attempt's reservation by name.
        self.release(conn)
        number = "reservation-%d" % (len(self.hooks) + 1)
        self.open[number] = admitted.relay_id
        self.hooks.append(admitted)
        conn.execute("INSERT INTO outcome_owned VALUES (?, 'open')", (number,))
        if self.mode == "engine":
            raise errors.error_for("E-ADMISSION-HOOK", hook="fixture.hook", kind="RuntimeError")
        if self.mode == "plain":
            raise RuntimeError("fixture")
        if self.mode == "ended":
            try:
                conn.execute("INSERT OR ROLLBACK INTO outcome_owned VALUES ('duplicate','open')")
            except sqlite3.Error:
                pass
        elif self.mode == "closed":
            conn.close()
        elif self.mode == "ok":
            self.release(conn)

    def void(self, conn, ctx):
        self.voids += 1
        if self.void_mode == "raise":
            raise RuntimeError("void failed")
        if self.void_mode == "interrupt":
            raise self.interrupt
        if self.void_mode == "outside":
            conn.execute("INSERT INTO outcome_other VALUES (1)")
        if self.void_mode == "ended":
            try:
                conn.execute("INSERT OR ROLLBACK INTO outcome_owned VALUES ('duplicate','open')")
            except sqlite3.Error:
                pass
        elif self.void_mode == "closed":
            conn.close()
        elif self.void_mode == "nested":
            submit.submit(conn, ctx, draft())
        elif self.void_mode == "bad":
            return "done"
        else:
            self.release(conn)
        return self.answer


class TestAdmissionOutcome(Store):
    """Breaks: final answers before a durable void, and leaked recovery state."""

    def setUp(self):
        super().setUp()
        # Construct the new interface once, before any case's subtests.
        self.outcome_context = replace(self.ctx(), after_admit=lambda *a: None,
                                       after_rollback=None)

    def fixture(self, *, mode="engine", void_mode="normal", failures=(), answer="voided",
                callback=True):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "outcome.db"
        conn = sqlite3.connect(path, factory=OutcomeConnection)
        self.addCleanup(conn.close)
        conn.configure()
        conn.execute("PRAGMA foreign_keys=ON")
        schema.init_v3(conn)
        platform_rows(conn)
        conn.executescript("CREATE TABLE outcome_owned (number TEXT PRIMARY KEY, state TEXT);"
                           "INSERT INTO outcome_owned VALUES ('duplicate','open');"
                           "CREATE TABLE outcome_other (id INTEGER);")
        conn.configure(failures)
        reservations = OutcomeReservations()
        reservations.mode, reservations.void_mode = mode, void_mode
        reservations.answer = answer
        conn.reservations = reservations
        patch = mock.patch.dict(schema.TABLE_OWNERS, {"outcome_owned": "authority"})
        patch.start()
        self.addCleanup(patch.stop)
        ctx = replace(self.outcome_context, after_admit=reservations.hook,
                      after_rollback=reservations.void if callback else None,
                      after_admit_writes=frozenset({"outcome_owned"}))
        return conn, ctx, reservations, path

    def outcome(self, conn, ctx, data=None):
        try:
            return submit.submit(conn, ctx, draft() if data is None else data)
        except Exception as error:
            return error

    def state(self, conn):
        return tuple(conn.execute("SELECT count(*) FROM " + table).fetchone()[0]
                     for table in ("relays", "refusals"))

    def fault(self, key, nth=2, *, after=False, code=10):
        error = sqlite3.OperationalError("fixture failure")
        if code is not None:
            error.sqlite_errorcode = code
        return key, nth, after, error

    def assert_unknown(self, outcome, *, variant=False):
        self.assertIsInstance(outcome, errors.EngineError, repr(outcome))
        self.assertEqual(outcome.code, "E-ADMISSION-UNKNOWN")
        self.assertEqual(outcome.cause, (
            "whether this draft was stored is not yet known: the store did not confirm its commit"
            if variant else "this draft was not stored, and whether what the admission hook "
            + submit._hook_name(OutcomeReservations.hook)
            + " reserved was released is not yet known"))
        self.assertIsNone(outcome.__cause__)

    def assert_clean(self, conn, ctx, reservations, path, *, closed=False):
        self.assertNotIn(conn, submit._HOOK_FRAMES)
        self.assertLessEqual(reservations.voids, 1)
        if closed:
            fresh = sqlite3.connect(path)
            self.addCleanup(fresh.close)
            fresh.execute("PRAGMA foreign_keys=ON")
            self.assertEqual(self.state(fresh), (0, 0))
            self.assertIsInstance(submit.submit(fresh, self.ctx(), draft()), submit.Admitted)
        else:
            self.assertFalse(conn.in_transaction)
            self.assertIsInstance(submit.submit(conn, self.ctx(), draft()), submit.Admitted)

    def test_busy_places_fault_answers(self):
        # Breaks: missing one pre-lock origin, wrapping caller code, or recording busy refusal.
        replay_sql = ("SELECT ID, HANDLE, CREATED_AT, DRAFT_SHA256 FROM RELAYS"
            " WHERE COALESCE(SENDER_SEAT_ID, SENDER_SPECIAL) = ? AND SUBMISSION_KEY = ?")
        parent_sql = ("SELECT 1 FROM RELAYS WHERE ID = ? AND COALESCE(SENDER_SEAT_ID, SENDER_SPECIAL) = ?"
            " UNION ALL SELECT 1 FROM RECIPIENTS WHERE RELAY_ID = ? AND COALESCE(SEAT_ID, SPECIAL) = ?")
        cases = (
            ("replay", replay_sql, 5, True),
            ("checked", replay_sql, 5, True),
            ("parent-handle", "SELECT ID, BUNDLE_ID FROM RELAYS WHERE PROJECT_ID = ? AND HANDLE = ?", 5, True),
            ("parent-member", parent_sql, 5, True),
            ("answers", "SELECT OPENED_AT FROM RECIPIENTS WHERE RELAY_ID = ? AND COALESCE(SEAT_ID, SPECIAL) = ?", 5, True),
            ("repository", "SELECT ID FROM REPOSITORIES WHERE PROJECT_ID = ? AND NAME = ?", 5, True),
            ("begin", "BEGIN IMMEDIATE", 5, True),
            ("snapshot", "BEGIN IMMEDIATE", 517, True),
            ("commit", "COMMIT", 5, True),
            ("refusal-begin", "BEGIN IMMEDIATE", 5, True),
            ("refusal-commit", "COMMIT", 5, True),
            ("preflight", "PRAGMA FOREIGN_KEYS", 5, False),
            ("locked-replay", replay_sql, 5, False),
            ("checkout", None, 5, False),
            ("sender", "SELECT 1", 5, False),
            ("refusal-insert", "INSERT INTO REFUSALS (PROJECT_ID, SEAT_ID, SPECIAL, CODE, LINE, AT, DRAFT_SHA256) VALUES (?, ?, ?, ?, ?, ?, ?)", 5, False),
        )
        for name, sql, code, converts in cases:
            with self.subTest(place=name):
                conn, ctx, reservations, path = self.fixture(mode="ok", callback=False)
                ctx = replace(ctx, submission_key="busy-fault")
                data = draft()
                if name.startswith("parent-") or name == "answers":
                    seeded = submit.submit(conn, replace(ctx, submission_key="seed"), draft())
                    if name == "answers":
                        conn.execute("UPDATE recipients SET opened_at=1 WHERE relay_id=?", (seeded.relay_id,))
                        conn.commit()
                        data = draft(answers=("#%d" % seeded.handle,))
                    else:
                        data = draft(parent="#%d" % seeded.handle)
                if name in ("repository", "checkout"):
                    data = draft(refs=("bivpak@main:design.md",))
                if name.startswith("refusal-"):
                    data = b"invalid\n"
                if name == "checked":
                    ctx = replace(ctx, sender_check=lambda c: None)
                if name == "sender":
                    ctx = replace(ctx, sender_check=lambda c: c.execute("SELECT 1").fetchone())
                if name == "checkout":
                    fault = sqlite3.OperationalError("checkout busy")
                    fault.sqlite_errorcode = 5
                    class BusyDirectory(FakeDirectory):
                        def checkout(self, repo):
                            raise fault
                    ctx = replace(ctx, directory=BusyDirectory())
                before = self.state(conn)
                markers = conn.execute("SELECT * FROM recipients ORDER BY relay_id, seat_id").fetchall()
                if sql is not None:
                    nth = conn.operations.get(sql, 0) + (2 if name == "locked-replay" else 1)
                    conn.failures.append(self.fault(sql, nth, code=code))
                outcome = self.outcome(conn, ctx, data)
                if converts:
                    self.assertEqual(getattr(outcome, "code", None), "E-STORE-BUSY", repr(outcome))
                else:
                    self.assertIsInstance(outcome, sqlite3.OperationalError, repr(outcome))
                    self.assertEqual(outcome.sqlite_errorcode, 5)
                self.assertEqual(self.state(conn), before)
                self.assertEqual(conn.execute("SELECT * FROM recipients ORDER BY relay_id, seat_id").fetchall(), markers)
                self.assertFalse(conn.in_transaction)

    def test_after_rollback_context(self):
        # Breaks: accepting an unusable callback or calling it before the hook.
        with self.assertRaises(ValueError):
            replace(self.ctx(), after_admit=lambda *a: None, after_rollback=3)
        with self.assertRaises(ValueError):
            replace(self.ctx(), after_rollback=lambda *a: None)
        for which in ("sender", "header", "snapshot"):
            with self.subTest(which=which):
                conn, ctx, reservations, path = self.fixture()
                data = draft()
                if which == "sender":
                    def refuse(c):
                        raise errors.error_for("E-ADMISSION-HOOK", hook="fixture.check", kind="RuntimeError")
                    ctx = replace(ctx, sender_check=refuse)
                    want = "E-ADMISSION-HOOK"
                elif which == "header":
                    data = b"invalid\n"
                    want = "E-HEADER"
                else:
                    artifact = path.parent / "design.md"
                    artifact.write_bytes(b"first")
                    ref = "file:" + str(artifact)
                    request = submit.submit(conn, self.ctx(), draft(kind="DESIGN", needs="review",
                        to="v3-engine.implementer", refs=(ref,)))
                    artifact.write_bytes(b"changed")
                    ctx = replace(ctx, sender=IMPL)
                    data = draft(kind="DESIGN-REVIEW", verdict="approve",
                        parent="#%d" % request.handle, refs=(ref,))
                    want = "E-SNAPSHOT-STALE"
                result = self.outcome(conn, ctx, data)
                self.assertIsInstance(result, errors.EngineError, repr(result))
                if which == "header":
                    self.assertTrue(result.code.startswith("E-"))
                else:
                    self.assertEqual(result.code, want)
                self.assertEqual(reservations.voids, 0)
                self.assertEqual(reservations.hooks, [])

    def test_path_h_answers_after_void(self):
        # Breaks: raising before the void commits, or refusing after a failed void.
        for mode in ("engine", "plain", "ended"):
            with self.subTest(mode=mode):
                conn, ctx, r, path = self.fixture(mode=mode)
                result = self.outcome(conn, ctx)
                self.assertIsInstance(result, errors.EngineError, repr(result))
                self.assertEqual(result.code, "E-ADMISSION-HOOK")
                self.assertEqual(self.state(conn), (0, 1))
                self.assertEqual(r.open, {})
                self.assertEqual(r.voids, 1)
                self.assertEqual(conn.events.count("COMMIT"), 1)
        for which in ("begin", "callback", "commit"):
            with self.subTest(which=which):
                failures = [self.fault("BEGIN IMMEDIATE")] if which == "begin" else (
                    [self.fault("COMMIT", 1)] if which == "commit" else [])
                conn, ctx, r, path = self.fixture(failures=failures,
                    void_mode="raise" if which == "callback" else "normal")
                self.assert_unknown(self.outcome(conn, ctx))
                self.assertEqual(self.state(conn), (0, 0))
                self.assertIn("reservation-1", r.open)

    def test_records_fault_inside_admission_hook_keeps_cause_and_recovers(self):
        conn, ctx, reservations, _path = self.fixture(mode="ok")
        fault = approvals.RecordsFault("authority.store-reverted")

        def fail(c, admitted, data, context):
            reservations.hook(c, admitted, data, context)
            raise fault

        ctx = replace(ctx, after_admit=fail)
        result = self.outcome(conn, ctx)
        self.assertIsInstance(result, errors.EngineError)
        self.assertEqual(result.code, "E-AUTHORITY-STORE-REVERTED")
        self.assertIs(result.__cause__, fault)
        self.assertEqual(reservations.voids, 1)
        self.assertEqual(self.state(conn), (0, 1))

    def test_records_fault_after_hook_transaction_ended_keeps_ended_answer(self):
        conn, ctx, reservations, _path = self.fixture(mode="ended")
        fault = approvals.RecordsFault("authority.store-reverted")

        def fail(c, admitted, data, context):
            reservations.hook(c, admitted, data, context)
            self.assertFalse(c.in_transaction)
            raise fault

        result = self.outcome(conn, replace(ctx, after_admit=fail))
        self.assertIsInstance(result, errors.EngineError)
        self.assertEqual(result.code, "E-ADMISSION-HOOK")
        self.assertEqual(result.cause_key, "error-admission-hook-ended-transaction-cause")

    def test_records_fault_after_hook_closes_connection_keeps_programming_error(self):
        conn, ctx, reservations, _path = self.fixture(mode="closed", callback=False)
        fault = approvals.RecordsFault("authority.store-reverted")

        def fail(c, admitted, data, context):
            reservations.hook(c, admitted, data, context)
            raise fault

        result = self.outcome(conn, replace(ctx, after_admit=fail))
        self.assertIsInstance(result, sqlite3.ProgrammingError)
        self.assertEqual(str(result), "the admission hook closed the store connection")
        self.assertEqual(reservations.voids, 0)

    def test_unmapped_records_fault_inside_hook_keeps_plain_failure_kind(self):
        conn, ctx, reservations, _path = self.fixture()
        fault = approvals.RecordsFault("authority.transaction-required")

        def fail(*args):
            raise fault

        result = self.outcome(conn, replace(ctx, after_admit=fail))
        self.assertIsInstance(result, errors.EngineError)
        self.assertEqual(result.code, "E-ADMISSION-HOOK")
        self.assertEqual(result.params["kind"], "RecordsFault")
        self.assertEqual(reservations.voids, 1)

    def test_path_x_closed_connection(self):
        # Breaks: attempting a void or an ordinary refusal on a closed connection.
        for callback in (True, False):
            with self.subTest(callback=callback):
                conn, ctx, r, path = self.fixture(mode="closed", callback=callback)
                result = self.outcome(conn, ctx)
                if callback:
                    self.assert_unknown(result)
                else:
                    self.assertIsInstance(result, sqlite3.ProgrammingError)
                self.assertEqual(r.voids, 0)
                self.assertNotIn(conn, submit._HOOK_FRAMES)
                fresh = sqlite3.connect(path)
                self.addCleanup(fresh.close)
                self.assertEqual(self.state(fresh), (0, 0))

    def test_already_voided_detail(self):
        # Breaks: omitting the notice detail or losing its admission-hook name.
        cases = (("H", "already-voided", "undone-with-notice"), ("H", None, None),
                 ("H", "voided", None), ("C", "already-voided", "undone-with-notice"))
        for path_kind, answer, detail in cases:
            with self.subTest(path=path_kind, answer=answer):
                failures = [self.fault("COMMIT", 1)] if path_kind == "C" else []
                conn, ctx, r, path = self.fixture(answer=answer, failures=failures,
                    mode="ok" if path_kind == "C" else "plain")
                result = self.outcome(conn, ctx)
                self.assertIsInstance(result, errors.EngineError, repr(result))
                self.assertEqual(result.code, "E-ADMISSION-COMMIT" if path_kind == "C"
                                 else "E-ADMISSION-HOOK")
                self.assertEqual(result.reservation, detail)
                if detail:
                    self.assertEqual(result.as_dict()["reservation_note"],
                        "what the admission hook " + submit._hook_name(r.hook)
                        + " reserved was undone by another writer, and the operator was told")
                else:
                    self.assertEqual(set(result.as_dict()), {"code", "cls", "cause", "remedy"})

    def test_after_rollback_frame(self):
        # Breaks: an unguarded recovery callback or accepting its ended transaction.
        for mode in ("outside", "ended", "closed", "nested", "bad"):
            with self.subTest(mode=mode):
                conn, ctx, r, path = self.fixture(void_mode=mode)
                self.assert_unknown(self.outcome(conn, ctx))
                fresh = sqlite3.connect(path)
                self.addCleanup(fresh.close)
                self.assertEqual(self.state(fresh), (0, 0))
                self.assertIn("reservation-1", r.open)
                self.assertNotIn(conn, submit._HOOK_FRAMES)

    def test_unknown_leaves_connection_clean(self):
        # Breaks: recovery retries, leaked frames, or a transaction left open.
        cases = [("engine", "normal", "begin"), ("engine", "raise", None),
                 ("engine", "normal", "commit"), ("closed", "normal", None)]
        cases += [("engine", mode, None) for mode in
                  ("outside", "ended", "closed", "nested", "bad")]
        for mode, void_mode, fault in cases:
            with self.subTest(mode=mode, void_mode=void_mode, fault=fault):
                failures = [self.fault("BEGIN IMMEDIATE")] if fault == "begin" else (
                    [self.fault("COMMIT", 1)] if fault == "commit" else [])
                conn, ctx, r, path = self.fixture(mode=mode, void_mode=void_mode, failures=failures)
                self.assert_unknown(self.outcome(conn, ctx))
                self.assert_clean(conn, ctx, r, path, closed=mode == "closed" or void_mode == "closed")

    def test_keyboard_interrupt_from_after_rollback(self):
        # Breaks: converting a control-flow exception to a wire refusal.
        conn, ctx, r, path = self.fixture(void_mode="interrupt")
        with self.assertRaises(KeyboardInterrupt) as caught:
            submit.submit(conn, ctx, draft())
        self.assertIs(caught.exception, r.interrupt)
        self.assertEqual(self.state(conn), (0, 0))
        self.assertFalse(conn.in_transaction)
        self.assertNotIn(conn, submit._HOOK_FRAMES)

    def test_path_c_answers_commit(self):
        # Breaks: exposing a raw commit error instead of a durable refusal.
        for code in (5, 10, None):
            with self.subTest(code=code):
                conn, ctx, r, path = self.fixture(mode="ok",
                    failures=[self.fault("COMMIT", 1, code=code)])
                result = self.outcome(conn, ctx)
                self.assertIsInstance(result, errors.EngineError, repr(result))
                self.assertEqual(result.code, "E-ADMISSION-COMMIT")
                self.assertEqual(self.state(conn), (0, 1))
                self.assertEqual(r.open, {})
                self.assertEqual(r.voids, 1)
                self.assertFalse(conn.in_transaction)

    def test_commit_then_raise_answers_receipt(self):
        # Breaks: recording a refusal for a relay that actually committed.
        conn, ctx, r, path = self.fixture(mode="ok",
            failures=[self.fault("COMMIT", 1, after=True)])
        result = self.outcome(conn, ctx)
        self.assertIsInstance(result, submit.Admitted, repr(result))
        self.assertEqual(result, r.hooks[0])
        self.assertEqual(self.state(conn), (1, 0))
        self.assertEqual(r.voids, 0)
        self.assertEqual(len(r.hooks), 1)
        self.assertFalse(conn.in_transaction)

    def test_path_c_unknown_forms(self):
        # Breaks: choosing unknown's variant by the recovery error, not commit's code.
        for code in (5, 10):
            for which in ("begin", "read", "callback", "commit"):
                with self.subTest(code=code, which=which):
                    failures = [self.fault("COMMIT", 1, code=code)]
                    if which == "begin":
                        failures.append(self.fault("BEGIN IMMEDIATE"))
                    elif which == "read":
                        failures.append(self.fault("SELECT 1 FROM RELAYS WHERE ID = ?", 1))
                    elif which == "commit":
                        failures.append(self.fault("COMMIT", 2))
                    conn, ctx, r, path = self.fixture(mode="ok", failures=failures,
                        void_mode="raise" if which == "callback" else "normal")
                    self.assert_unknown(self.outcome(conn, ctx), variant=code != 5)
                    self.assertEqual(self.state(conn), (0, 0))
                    self.assertIn("reservation-1", r.open)
                    self.assert_clean(conn, ctx, r, path)
        for which in ("begin", "read"):
            with self.subTest(committed=True, which=which):
                failures = [self.fault("COMMIT", 1, after=True), self.fault(
                    "BEGIN IMMEDIATE" if which == "begin" else "SELECT 1 FROM RELAYS WHERE ID = ?",
                    2 if which == "begin" else 1)]
                conn, ctx, r, path = self.fixture(mode="ok", failures=failures)
                self.assert_unknown(self.outcome(conn, ctx), variant=True)
                self.assertEqual(self.state(conn), (1, 0))
                self.assertEqual(r.voids, 0)
                self.assert_clean(conn, ctx, r, path)

    def test_authority_guard_raise(self):
        # Breaks: turning a failed authority void into a final admission answer.
        for path_kind in ("H", "C"):
            with self.subTest(path=path_kind):
                failures = [self.fault("COMMIT", 1, code=5)] if path_kind == "C" else []
                conn, ctx, r, path = self.fixture(
                    mode="ok" if path_kind == "C" else "engine",
                    void_mode="raise", failures=failures)
                self.assert_unknown(self.outcome(conn, ctx))
                self.assertEqual(self.state(conn), (0, 0))
                self.assert_clean(conn, ctx, r, path)

    def test_resubmission_after_unknown(self):
        # Breaks: duplicating a committed relay or abandoning an earlier reservation.
        for which in ("hook", "precommit", "stored", "void-committed"):
            with self.subTest(which=which):
                failures = []
                if which == "precommit":
                    failures = [self.fault("COMMIT", 1)]
                elif which == "stored":
                    failures = [self.fault("COMMIT", 1, after=True),
                                self.fault("SELECT 1 FROM RELAYS WHERE ID = ?", 1)]
                elif which == "void-committed":
                    failures = [self.fault("COMMIT", 1, after=True)]
                conn, ctx, r, path = self.fixture(
                    mode="ok" if which in ("precommit", "stored") else "engine",
                    void_mode="raise" if which in ("hook", "precommit") else "normal", failures=failures)
                data = draft()
                result = self.outcome(conn, ctx, data)
                self.assert_unknown(result, variant=which in ("precommit", "stored"))
                self.assertNotIn(conn, submit._HOOK_FRAMES)
                self.assertFalse(conn.in_transaction)
                self.assertLessEqual(r.voids, 1)
                first = r.hooks[0]
                if which == "void-committed":
                    self.assertEqual(self.state(conn), (0, 1))
                    self.assertNotIn("reservation-1", r.open)
                elif which != "stored":
                    self.assertIn("reservation-1", r.open)
                if which == "stored":
                    conn.close()
                    conn = sqlite3.connect(path)
                    self.addCleanup(conn.close)
                    conn.execute("PRAGMA foreign_keys=ON")
                r.mode, r.void_mode = "ok", "normal"
                retried = self.outcome(conn, ctx, data)
                self.assertIsInstance(retried, submit.Admitted, repr(retried))
                self.assertEqual(conn.execute("SELECT count(*) FROM relays").fetchone(), (1,))
                if which == "stored":
                    self.assertEqual((retried.relay_id, retried.handle), (first.relay_id, first.handle))
                    self.assertEqual(len(r.hooks), 1)
                else:
                    self.assertEqual(len(r.hooks), 2)
                    self.assertNotIn("reservation-1", r.open)
                    self.assertEqual(r.open, {})
                self.assertEqual(self.outcome(conn, ctx, data), retried)


class TestImportedParentBundle(Snapshots):
    def setUp(self):
        super().setUp()
        self.fixture_bytes = b"plan fixture\n"
        self.reference = self.artifact("imported-plan.md", self.fixture_bytes)
        self.conn.execute("BEGIN IMMEDIATE")
        request = imports.ImportedRelay(
            created_at=100, kind="PLAN", verdict=None, subject="old plan",
            sender=PLANNER.seat_id, sender_role=PLANNER.role, team_instance_id="t1",
            to=(IMPL.seat_id,), cc=(), parent_id=None, parent_spelling=None,
            body=b"historic plan\n", header_bytes=77, header_sha256="a" * 64,
        )
        self.old_plan = imports.import_relay_step(self.conn, PROJECT, request, marked_at_ms=200)
        review = replace(
            request, created_at=101, kind="PLAN-REVIEW", verdict="approve", subject="old review",
            sender=IMPL.seat_id, sender_role=IMPL.role, to=(PLANNER.seat_id,),
            cc=(ORCH.seat_id,), parent_id=self.old_plan, parent_spelling="#1",
            body=b"historic approval\n", header_sha256="b" * 64,
        )
        self.old_review = imports.import_relay_step(self.conn, PROJECT, review, marked_at_ms=200)
        self.conn.executemany(
            "INSERT INTO imported_relays"
            " (relay_id, root_uuid, seq, stamp, zone, utc_offset_s, rendered_path, origin,"
            " headers_json, source_sha256, original_phase, foreign_to_json, delivery_marked_at)"
            " VALUES (?, '01000000-0000-4000-8000-000000000000', ?, '20261118-190000', 'UTC',"
            " 0, ?, 'engine', '{}', ?, ?, NULL, 200)",
            [(self.old_plan, 1, "engine/plan.md", "a" * 64, "PLAN"),
             (self.old_review, 2, "engine/review.md", "b" * 64, "PLAN-REVIEW")],
        )
        self.conn.commit()

    def combined(self, parent=None, bundle="imported-review", subject="native plan"):
        data = draft(kind="PLAN", needs="review", to=IMPL.address, subject=subject,
                     parent=self.old_review if parent is None else parent, refs=(self.reference,))
        return data.replace(b"\nNEEDS:", b"\nBUNDLE: " + bundle.encode("ascii") + b"\nNEEDS:", 1)

    def ledger(self, conn):
        tables = ("bundles", "relays", "bodies", "edges", "recipients", "snapshots",
                  "git_states", "seat_activity", "imported_relays")
        return {table: conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in tables}

    def test_open_and_inherit(self):
        history = self.ledger(self.conn)
        observed = []

        def see_opening(conn, admitted, parsed, ctx):
            observed.extend(conn.execute(
                "SELECT bundle_id, parent_id, target_relay_id FROM relays"
                " JOIN edges ON edges.from_relay_id=relays.id AND edges.kind='parent'"
                " WHERE relays.id=?", (admitted.relay_id,),
            ).fetchall())

        result = submit.submit(self.conn, replace(self.ctx(), after_admit=see_opening),
                               self.combined(parent="#2"))
        row = self.relay(result.relay_id)
        bundle = row["bundle_id"]
        self.assertIsNotNone(bundle)
        self.assertEqual(row["parent_id"], self.old_review)
        self.assertEqual(observed, [(bundle, self.old_review, self.old_review)])
        self.assertEqual(self.conn.execute(
            "SELECT project_id, name, team_instance_id, opened_by_seat_id, opened_by_special"
            " FROM bundles WHERE id=?", (bundle,)).fetchone(),
            (PROJECT, "imported-review", "t1", PLANNER.seat_id, None))
        self.assertEqual(self.conn.execute(
            "SELECT spelling, target_relay_id FROM edges WHERE from_relay_id=? AND kind='parent'",
            (result.relay_id,)).fetchall(), [("#2", self.old_review)])
        path = self.reference.removeprefix("file:")
        digest = hashlib.sha256(self.fixture_bytes).hexdigest()
        self.assertEqual(self.conn.execute(
            "SELECT artifact, content_sha256, bytes_len, locked_by FROM snapshots WHERE relay_id=?",
            (result.relay_id,)).fetchall(), [(path, digest, len(self.fixture_bytes), None)])
        meta = {
            "kind": "PLAN", "to": [IMPL.address], "cc": [], "parent": self.old_review,
            "bundle": "imported-review", "verdict": None, "needs": "review", "subject": "native plan",
            "refs": [{"type": "path", "target_path": path}],
            "findings": [], "fixes": [], "resolves": [],
        }
        self.assertEqual(row["meta_sha256"], hashlib.sha256(jcs.jcs_encode(meta)).hexdigest())
        child = self.submit(draft(parent=result.relay_id, to=PLANNER.address), sender=IMPL)
        self.assertEqual(self.relay(child.relay_id)["bundle_id"], bundle)
        after = self.ledger(self.conn)
        for table in ("relays", "bodies", "edges", "imported_relays"):
            self.assertEqual(after[table][:len(history[table])], history[table], table)
        columns = [item[1] for item in self.conn.execute("PRAGMA table_info(recipients)")]
        expected = [dict(zip(columns, entry)) for entry in history["recipients"]]
        for recipient in expected:
            if recipient["relay_id"] == self.old_review and recipient["seat_id"] == PLANNER.seat_id:
                self.assertIsNone(recipient["answered_by"])
                recipient["answered_by"] = result.relay_id
        self.assertEqual(after["recipients"][:len(expected)],
                         [tuple(recipient.values()) for recipient in expected])

    def test_eligibility_refusals(self):
        bundled = self.submit(draft(bundle="imported-review", to=IMPL.address))
        foreign = self.submit(draft(bundle="foreign", to=FOREIGN.address), sender=FOREIGN)
        native_null = self.submit(draft(parent=self.old_review, to=IMPL.address))
        self.assertIsNone(self.relay(native_null.relay_id)["bundle_id"])
        for parent, sender, code in (
            ("#9999", PLANNER, "E-PARENT-UNKNOWN"),
            (foreign.relay_id, PLANNER, "E-PARENT-UNKNOWN"),
            (self.old_review, OTHER, "E-PARENT-NOT-MEMBER"),
            (bundled.relay_id, PLANNER, "E-BUNDLE-PARENT-HAS-BUNDLE"),
            (native_null.relay_id, PLANNER, "E-BUNDLE-PARENT-NOT-IMPORTED"),
        ):
            with self.subTest(code=code, parent=parent):
                before = self.ledger(self.conn)
                error = self.refused(code, self.combined(parent=parent), sender, line=3)
                self.assertEqual(error.params["value"], parent)
                self.assertEqual(self.ledger(self.conn), before)

    def test_name_scope_and_ordinary_inheritance(self):
        foreign = self.submit(draft(bundle="imported-review", to=FOREIGN.address), sender=FOREIGN)
        result = self.submit(self.combined())
        bundle = self.relay(result.relay_id)["bundle_id"]
        self.assertNotEqual(bundle, self.relay(foreign.relay_id)["bundle_id"])
        self.conn.execute("UPDATE bundles SET closed_at=200 WHERE id=?", (bundle,))
        self.conn.commit()
        error = self.refused("E-BUNDLE-NAME-TAKEN", self.combined(), line=4)
        self.assertEqual(error.params["value"], "imported-review")
        joined = self.submit(draft(bundle="imported-review", to=IMPL.address))
        self.assertEqual(self.relay(joined.relay_id)["bundle_id"], bundle)
        for parent, expected in ((result.relay_id, bundle), (self.old_review, None)):
            child = self.submit(draft(parent=parent, to=IMPL.address))
            self.assertEqual(self.relay(child.relay_id)["bundle_id"], expected)

    def test_internal_filing_refused(self):
        witnessed = []

        def hook(conn, admitted, parsed, ctx):
            def state():
                return {table: conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                        for table in ("relays", "bundles", "recipients", "edges", "snapshots")}

            before = state()
            try:
                submit.file_system_relay(conn, ctx, self.combined())
            except errors.EngineError as error:
                witnessed.append((error.code, error.params, before == state()))

        outer = submit.submit(self.conn, replace(self.ctx(), after_admit=hook),
                              draft(bundle="outer", to=IMPL.address))
        self.assertEqual(witnessed, [("E-FIELD-FORBIDDEN", {
            "line": 4, "field": "BUNDLE",
            "rule": "BUNDLE with PARENT requires a live PLAN with NEEDS review",
        }, True)])
        self.assertEqual(self.relay(outer.relay_id)["kind"], "SITREP")
        self.assertEqual(self.conn.execute("SELECT name FROM bundles").fetchall(), [("outer",)])

    def test_replay_and_competing_keys(self):
        class ScheduledWriter(sqlite3.Connection):
            before_begin = None

            def execute(self, sql, parameters=()):
                if sql == "BEGIN IMMEDIATE" and self.before_begin is not None:
                    callback, self.before_begin = self.before_begin, None
                    callback()
                return super().execute(sql, parameters)

        for mode, code in (("exact", None), ("changed", "E-SUBMISSION-KEY-REUSED"),
                           ("competing", "E-BUNDLE-NAME-TAKEN")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "race.sqlite"
                first = sqlite3.connect(path, factory=ScheduledWriter)
                second = None
                try:
                    self.conn.backup(first)
                    first.execute("PRAGMA foreign_keys=ON")
                    self.assertEqual(first.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
                    second = submit.open_store(path)
                    receipts, winner_state, hook_calls = [], [], []

                    def hook(conn, admitted, parsed, ctx):
                        hook_calls.append(admitted.relay_id)

                    data = self.combined()
                    incoming = self.combined(subject="changed") if mode == "changed" else data
                    winner = replace(self.ctx(submission_key="winner"), after_admit=hook)
                    contender = replace(winner, submission_key="other") if mode == "competing" else winner

                    def commit_winner():
                        receipts.append(submit.submit(second, winner, data))
                        winner_state.append(self.ledger(second))

                    first.before_begin = commit_winner
                    if code is None:
                        actual = submit.submit(first, contender, incoming)
                        self.assertEqual(actual, receipts[0])
                    else:
                        with self.assertRaises(errors.EngineError) as caught:
                            submit.submit(first, contender, incoming)
                        self.assertEqual(caught.exception.code, code)
                    self.assertFalse(first.in_transaction)
                    self.assertEqual(self.ledger(first), winner_state[0])
                    self.assertEqual(hook_calls, [receipts[0].relay_id])
                    self.assertEqual(first.execute("SELECT name FROM bundles").fetchall(),
                                     [("imported-review",)])
                    self.assertEqual(first.execute("SELECT code FROM refusals").fetchall(),
                                     [] if code is None else [(code,)])
                finally:
                    if second is not None:
                        second.close()
                    first.close()

    def test_post_allocation_rollback_and_retry(self):
        self.conn.execute("CREATE TABLE imported_bundle_fixture (relay_id TEXT NOT NULL)")
        self.conn.commit()
        before = self.ledger(self.conn)
        observed = []

        def record(conn, admitted, parsed, ctx):
            observed.append(conn.execute(
                "SELECT bundle_id, parent_id FROM relays WHERE id=?", (admitted.relay_id,)
            ).fetchone())
            conn.execute("INSERT INTO imported_bundle_fixture VALUES (?)", (admitted.relay_id,))

        def fail(conn, admitted, parsed, ctx):
            record(conn, admitted, parsed, ctx)
            raise RuntimeError("controlled after-allocation failure")

        with mock.patch.dict(schema.TABLE_OWNERS, {"imported_bundle_fixture": "authority"}):
            ctx = replace(self.ctx(submission_key="retry"), after_admit=fail,
                          after_admit_writes=frozenset({"imported_bundle_fixture"}))
            data = self.combined()
            with self.assertRaises(errors.EngineError) as caught:
                submit.submit(self.conn, ctx, data)
            self.assertEqual(caught.exception.code, "E-ADMISSION-HOOK")
            self.assertIsNotNone(observed[0][0])
            self.assertEqual(observed[0][1], self.old_review)
            self.assertFalse(self.conn.in_transaction)
            self.assertEqual(self.ledger(self.conn), before)
            self.assertEqual(self.conn.execute("SELECT * FROM imported_bundle_fixture").fetchall(), [])
            self.assertEqual(self.conn.execute("SELECT code FROM refusals").fetchall(),
                             [("E-ADMISSION-HOOK",)])

            result = submit.submit(self.conn, replace(ctx, after_admit=record), data)
        self.assertEqual(self.conn.execute("SELECT name FROM bundles").fetchall(), [("imported-review",)])
        self.assertEqual(self.conn.execute("SELECT * FROM imported_bundle_fixture").fetchall(),
                         [(result.relay_id,)])
        self.assertEqual(len(observed), 2)
        self.assertFalse(self.conn.in_transaction)


class TestImportStep(Store):
    """Import contract: wrong writes, markers, guards, order and rollback fail here."""

    def imported(self, module, **changes):
        values = dict(created_at=100, kind="SITREP", verdict=None, subject="old relay",
                      sender=PLANNER.seat_id, sender_role="planner", team_instance_id="t1",
                      to=(IMPL.seat_id,), cc=(OTHER.seat_id,), parent_id=None,
                      parent_spelling=None, body=b"old body\n", header_bytes=77,
                      header_sha256="a" * 64)
        values.update(changes)
        return module.ImportedRelay(**values)

    def attempt(self, operation):
        try:
            return operation(), None
        except Exception as error:
            return None, error

    def tables(self):
        names = [row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        return {name: self.conn.execute('SELECT * FROM "' + name + '" ORDER BY rowid').fetchall()
                for name in names}

    def test_import_writes_native_rows(self):
        # I1/I2/I20: wrong needs, CC delivery or parent digest must change a real row.
        try:
            import relay_engine.imports as imports
        except ModuleNotFoundError as error:
            self.fail(str(error))
        from relay_engine import jcs
        parent = self.submit(draft(to="v3-engine.implementer"))
        relay = self.imported(imports, created_at=self.clock + 1,
                              parent_id=parent.relay_id, parent_spelling="#1",
                              kind="PLAN-REVIEW", verdict="approve")
        self.conn.execute("BEGIN IMMEDIATE")
        relay_id, error = self.attempt(lambda: imports.import_relay_step(
            self.conn, PROJECT, relay, marked_at_ms=self.clock + 20))
        self.assertIsNone(error, repr(error))
        self.assertTrue(self.conn.in_transaction)
        self.conn.commit()
        row = self.relay(relay_id)
        self.assertEqual({key: row[key] for key in (
            "handle", "project_id", "team_instance_id", "kind", "verdict", "needs", "subject",
            "parent_id", "sender_seat_id", "sender_special", "sender_role", "created_at",
            "body_bytes", "header_bytes", "bundle_id", "git_state_id", "submission_key",
            "draft_sha256")}, dict(handle=2, project_id=PROJECT, team_instance_id="t1",
            kind="PLAN-REVIEW", verdict="approve", needs="none", subject="old relay",
            parent_id=parent.relay_id, sender_seat_id=PLANNER.seat_id, sender_special=None,
            sender_role="planner", created_at=self.clock + 1, body_bytes=9, header_bytes=77,
            bundle_id=None, git_state_id=None, submission_key=None, draft_sha256=None))
        self.assertGreater(relay_id, parent.relay_id)
        self.assertEqual(row["body_sha256"], hashlib.sha256(b"old body\n").hexdigest())
        expected_meta = hashlib.sha256(jcs.jcs_encode({
            "import": "2.9.7", "header_sha256": "a" * 64, "parent": parent.relay_id})).hexdigest()
        self.assertEqual(row["meta_sha256"], expected_meta)
        self.assertEqual(self.conn.execute("SELECT body FROM bodies WHERE relay_id = ?",
                                          (relay_id,)).fetchone(), (b"old body\n",))
        self.assertEqual(self.conn.execute(
            "SELECT coalesce(seat_id, special), role, delivered_at, opened_at, answered_by"
            " FROM recipients WHERE relay_id = ? ORDER BY rowid", (relay_id,)).fetchall(),
            [(IMPL.seat_id, "to", self.clock + 20, self.clock + 20, None),
             (OTHER.seat_id, "cc", None, self.clock + 20, None)])
        self.assertEqual(self.conn.execute(
            "SELECT ordinal, kind, target_type, spelling, target_relay_id FROM edges"
            " WHERE from_relay_id = ?", (relay_id,)).fetchall(),
            [(1, "parent", "relay", "#1", parent.relay_id)])

    def test_import_writes_only_its_rows(self):
        # I4: answering a parent's recipient or any other table write is forbidden.
        try:
            import relay_engine.imports as imports
        except ModuleNotFoundError as error:
            self.fail(str(error))
        from relay_engine import queries
        parent = self.submit(draft(to="v3-engine.planner"))
        before = self.tables()
        writes = []
        def authorize(action, table, column, database, trigger):
            if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                writes.append((action, table, database))
            return sqlite3.SQLITE_OK
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.set_authorizer(authorize)
        try:
            relay_id, error = self.attempt(lambda: imports.import_relay_step(
                self.conn, PROJECT, self.imported(imports, created_at=self.clock + 1,
                    parent_id=parent.relay_id, parent_spelling="#1"),
                marked_at_ms=self.clock + 2))
        finally:
            self.conn.set_authorizer(None)
        self.assertIsNone(error, repr(error))
        self.conn.commit()
        self.assertTrue(writes)
        self.assertEqual({table for _, table, _ in writes},
                         {"relays", "bodies", "recipients", "edges"})
        self.assertTrue(all(action == sqlite3.SQLITE_INSERT and database == "main"
                            for action, _, database in writes), writes)
        after = self.tables()
        for table in before:
            if table not in {"relays", "bodies", "recipients", "edges"}:
                self.assertEqual(after[table], before[table], table)
        for table in ("relays", "bodies", "recipients", "edges"):
            self.assertEqual(after[table][:len(before[table])], before[table], table)
        flags = queries.unopened_flags(self.conn, PROJECT, self.clock + 10)
        self.assertFalse(any(flag.relay_id == relay_id for flag in flags), flags)

    def test_import_contract_refusals(self):
        # I6-I13: each removed contract stage must return the wrong captured outcome.
        try:
            import relay_engine.imports as imports
        except ModuleNotFoundError as error:
            self.fail(str(error))
        parent = self.submit(draft())
        foreign = self.submit(draft(to=FOREIGN.address), sender=FOREIGN)
        good = self.imported(imports, created_at=self.clock + 1)
        cases = [
            ("project", "absent", replace(good, sender="operator", sender_role=None,
                team_instance_id=None, to=(), cc=()), self.clock + 10),
            ("kind", PROJECT, replace(good, kind="BOOT"), self.clock + 10),
            ("verdict", PROJECT, replace(good, verdict="approve"), self.clock + 10),
            ("system", PROJECT, replace(good, sender="system", sender_role=None,
                                        team_instance_id=None), self.clock + 10),
            ("foreign sender", PROJECT, replace(good, sender=FOREIGN.seat_id,
                sender_role=FOREIGN.role, team_instance_id=FOREIGN.team_instance_id),
                self.clock + 10),
            ("sender role", PROJECT, replace(good, sender_role="implementer"), self.clock + 10),
            ("sender team", PROJECT, replace(good, team_instance_id="t2"), self.clock + 10),
            ("operator role", PROJECT, replace(good, sender="operator", sender_role="planner",
                                               team_instance_id=None), self.clock + 10),
            ("foreign party", PROJECT, replace(good, to=(FOREIGN.seat_id,)), self.clock + 10),
            ("duplicate party", PROJECT, replace(good, cc=good.to), self.clock + 10),
            ("foreign parent", PROJECT, replace(good, parent_id=foreign.relay_id,
                                                 parent_spelling="#1"), self.clock + 10),
            ("parent spelling", PROJECT, replace(good, parent_id=parent.relay_id), self.clock + 10),
            ("time", PROJECT, replace(good, created_at=-1), self.clock + 10),
            ("marker", PROJECT, good, self.clock),
            ("digest", PROJECT, replace(good, header_sha256="bad"), self.clock + 10),
            ("header size", PROJECT, replace(good, header_bytes=-1), self.clock + 10),
            ("body", PROJECT, replace(good, body="not bytes"), self.clock + 10),
            ("subject", PROJECT, replace(good, subject=None), self.clock + 10),
        ]
        self.conn.execute("BEGIN IMMEDIATE")
        before = self.tables()
        for name, project, relay, marker in cases:
            with self.subTest(case=name):
                _, error = self.attempt(lambda: imports.import_relay_step(
                    self.conn, project, relay, marked_at_ms=marker))
                self.assertIsInstance(error, ValueError, repr(error))
                self.assertTrue(self.conn.in_transaction)
                self.assertEqual(self.tables(), before)
        self.conn.rollback()

    def test_import_order_refusals(self):
        # I15: accepting equal timestamps must fail by an outcome assertion.
        try:
            import relay_engine.imports as imports
        except ModuleNotFoundError as error:
            self.fail(str(error))
        self.conn.execute("BEGIN IMMEDIATE")
        first, error = self.attempt(lambda: imports.import_relay_step(
            self.conn, PROJECT, self.imported(imports), marked_at_ms=200))
        self.assertIsNone(error, repr(error))
        self.conn.commit()
        live, error = self.attempt(lambda: self.submit(draft()))
        self.assertIsNone(error, repr(error))
        self.assertGreater(live.relay_id, first)
        self.conn.execute("BEGIN IMMEDIATE")
        before = self.tables()
        for at in (100, live.created_at_ms - 1, live.created_at_ms):
            with self.subTest(at=at):
                _, error = self.attempt(lambda: imports.import_relay_step(
                    self.conn, PROJECT, self.imported(imports, created_at=at),
                    marked_at_ms=self.clock + 1))
                self.assertIsInstance(error, ValueError, repr(error))
                self.assertEqual(self.tables(), before)
        self.conn.rollback()

    def test_import_needs_a_transaction(self):
        # I17/I21: missing transaction or sender frame guard yields a wrong message/outcome.
        try:
            import relay_engine.imports as imports
        except ModuleNotFoundError as error:
            self.fail(str(error))
        relay = self.imported(imports, created_at=self.clock + 10)
        def call():
            return imports.import_relay_step(self.conn, PROJECT, relay, marked_at_ms=self.clock + 20)

        _, error = self.attempt(call)
        self.assertIsInstance(error, ValueError, repr(error))
        self.assertFalse(self.conn.in_transaction)
        self.conn.execute("PRAGMA foreign_keys = OFF")
        self.conn.execute("BEGIN")
        _, error = self.attempt(call)
        self.assertIsInstance(error, ValueError, repr(error))
        self.conn.rollback()
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("BEGIN")
        before = self.tables()
        submit._READ_GUARDS[self.conn] = True
        try:
            _, error = self.attempt(call)
        finally:
            submit._READ_GUARDS.pop(self.conn)
        self.assertIsInstance(error, sqlite3.DatabaseError, repr(error))
        self.assertEqual(str(error), "import is not allowed during a read guard")
        with submit._hook_frame(self.conn, self.ctx(), "fixture.hook"):
            _, error = self.attempt(call)
        self.assertIsInstance(error, sqlite3.DatabaseError, repr(error))
        self.assertEqual(str(error), "import is not allowed during a hook")
        self.assertEqual(self.tables(), before)
        self.conn.rollback()
        captured = []
        def sender_check(conn):
            captured.append(self.attempt(call)[1])
        ctx = replace(self.ctx(), sender_check=sender_check)
        _, outer_error = self.attempt(lambda: submit.submit(self.conn, ctx, draft()))
        self.assertIsNone(outer_error, repr(outer_error))
        self.assertEqual(len(captured), 2)
        for error in captured:
            self.assertIsInstance(error, sqlite3.DatabaseError, repr(error))
            self.assertEqual(str(error), "import is not allowed during a sender check")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM relays").fetchone(), (1,))

    def test_import_refusal_keeps_caller_writes(self):
        # I16: skipped rollback leaves relay/body rows after the caller commits the late fault.
        try:
            import relay_engine.imports as imports
        except ModuleNotFoundError as error:
            self.fail(str(error))
        for mode in ("early", "late", "caller rollback"):
            with self.subTest(mode=mode):
                self.conn.execute("BEGIN IMMEDIATE")
                self.conn.execute(f"UPDATE projects SET name = 'caller' WHERE id = '{PROJECT}'")
                relay = self.imported(imports, kind="BOOT" if mode == "early" else "SITREP")
                trace = []
                if mode == "late":
                    self.conn.execute("CREATE TEMP TRIGGER import_fault BEFORE INSERT ON main.recipients"
                                      " BEGIN SELECT RAISE(ABORT, 'fixture late fault'); END")
                    self.conn.set_trace_callback(trace.append)
                try:
                    _, error = self.attempt(lambda: imports.import_relay_step(
                        self.conn, PROJECT, relay, marked_at_ms=200))
                finally:
                    self.conn.set_trace_callback(None)
                if mode == "early":
                    self.assertIsInstance(error, ValueError, repr(error))
                elif mode == "late":
                    self.assertIsInstance(error, sqlite3.IntegrityError, repr(error))
                    self.assertEqual(str(error), "fixture late fault")
                    statements = [line.upper() for line in trace]
                    relay_at = next(i for i, line in enumerate(statements) if "INSERT INTO RELAYS" in line)
                    recipient_at = next(i for i, line in enumerate(statements) if "INSERT INTO RECIPIENTS" in line)
                    self.assertLess(relay_at, recipient_at)
                    self.conn.execute("DROP TRIGGER import_fault")
                else:
                    self.assertIsNone(error, repr(error))
                self.assertTrue(self.conn.in_transaction)
                self.assertEqual(self.conn.execute(f"SELECT name FROM projects WHERE id = '{PROJECT}'")
                                 .fetchone(), ("caller",))
                if mode == "caller rollback":
                    self.conn.rollback()
                else:
                    self.conn.commit()
                for table in ("relays", "bodies", "recipients", "edges"):
                    self.assertEqual(self.conn.execute("SELECT count(*) FROM " + table).fetchone(),
                                     (0,), table)
                if mode != "caller rollback":
                    self.assertEqual(self.conn.execute(f"SELECT name FROM projects WHERE id = '{PROJECT}'")
                                     .fetchone(), ("caller",))

    def test_import_handles_increase(self):
        # I23: a global max handle gives 4 instead of this project's next handle 3.
        try:
            import relay_engine.imports as imports
        except ModuleNotFoundError as error:
            self.fail(str(error))
        self.submit(draft())
        self.submit(draft())
        for _ in range(3):
            self.submit(draft(to=FOREIGN.address), sender=FOREIGN)
        self.clock += 3  # Both projects' setup admissions are earlier than this import.
        self.conn.execute("BEGIN IMMEDIATE")
        first, error = self.attempt(lambda: imports.import_relay_step(
            self.conn, PROJECT, self.imported(imports, created_at=self.clock),
            marked_at_ms=self.clock + 20))
        self.assertIsNone(error, repr(error))
        self.conn.commit()
        live, error = self.attempt(lambda: self.submit(draft()))
        self.assertIsNone(error, repr(error))
        self.conn.execute("BEGIN IMMEDIATE")
        second, error = self.attempt(lambda: imports.import_relay_step(
            self.conn, PROJECT, self.imported(imports, created_at=live.created_at_ms + 1),
            marked_at_ms=self.clock + 20))
        self.assertIsNone(error, repr(error))
        self.conn.commit()
        rows = self.conn.execute("SELECT id, handle FROM relays WHERE project_id = ?"
                                 " ORDER BY created_at", (PROJECT,)).fetchall()
        self.assertEqual(rows[-3:], [(first, 3), (live.relay_id, 4), (second, 5)])
        self.assertTrue(all(a[1] < b[1] for a, b in zip(rows, rows[1:])))

    def test_import_takes_no_identity(self):
        # I24: an ignored identity keyword must still violate the public interface.
        try:
            import relay_engine.imports as imports
        except ModuleNotFoundError as error:
            self.fail(str(error))
        import inspect
        parameters = inspect.signature(imports.import_relay_step).parameters
        self.assertEqual(tuple(parameters), ("conn", "project_id", "relay", "marked_at_ms"))
        self.assertIs(parameters["marked_at_ms"].kind, inspect.Parameter.KEYWORD_ONLY)
        relay = self.imported(imports)
        self.conn.execute("BEGIN IMMEDIATE")
        before = self.tables()
        _, error = self.attempt(lambda: imports.import_relay_step(
            self.conn, PROJECT, relay, marked_at_ms=200,
            identity=(submit.new_uuid7(relay.created_at), 10)))
        self.assertIsInstance(error, TypeError, repr(error))
        self.assertEqual(self.tables(), before)
        self.conn.rollback()

    def test_imported_lineage_is_not_unopened(self):
        # I3: an unmarked imported TO ancestor would appear as an unopened warning.
        try:
            import relay_engine.imports as imports
        except ModuleNotFoundError as error:
            self.fail(str(error))
        from relay_engine import queries
        self.conn.execute("BEGIN IMMEDIATE")
        first, error = self.attempt(lambda: imports.import_relay_step(
            self.conn, PROJECT, self.imported(imports, to=(IMPL.seat_id,), cc=()), marked_at_ms=200))
        self.assertIsNone(error, repr(error))
        second, error = self.attempt(lambda: imports.import_relay_step(
            self.conn, PROJECT, self.imported(imports, created_at=101, to=(), cc=(IMPL.seat_id,),
                parent_id=first, parent_spelling="#1"), marked_at_ms=200))
        self.assertIsNone(error, repr(error))
        self.conn.commit()
        live = self.submit(draft(kind="PLAN", needs="review", to="v3-engine.implementer", parent="#2"))
        result = queries.read(self.conn, live.relay_id, IMPL.seat_id, self.clock + 1)
        self.assertEqual(result.unopened, [])
        self.assertEqual(self.conn.execute("SELECT opened_at FROM recipients WHERE relay_id IN (?, ?)"
                                           " ORDER BY rowid", (first, second)).fetchall(), [(200,), (200,)])

    def test_relay_writers_census(self):
        # I5/I19: keyed imports or system relays called imported break the writer partition.
        try:
            import relay_engine.imports as imports
        except ModuleNotFoundError as error:
            self.fail(str(error))
        from relay_engine import queries
        self.conn.execute("BEGIN IMMEDIATE")
        imported, error = self.attempt(lambda: imports.import_relay_step(
            self.conn, PROJECT, self.imported(imports), marked_at_ms=200))
        self.assertIsNone(error, repr(error))
        self.conn.commit()
        seat = self.submit(draft())
        operator = self.submit(draft(), sender=SEATS["operator"])
        system_ids = []
        def hook(conn, admitted, parsed, ctx):
            system_ids.append(submit.file_system_relay(conn, ctx, draft()))
        ctx = replace(self.ctx(), after_admit=hook)
        _, error = self.attempt(lambda: submit.submit(self.conn, ctx, draft()))
        self.assertIsNone(error, repr(error))
        self.assertEqual(len(system_ids), 1)
        system = system_ids[0].relay_id
        for relay_id, expected in ((seat.relay_id, False), (operator.relay_id, False),
                                   (system, False), (imported, True)):
            with self.subTest(relay_id=relay_id):
                self.assertIs(queries.read(self.conn, relay_id, IMPL.seat_id, self.clock + 10)
                              .envelope["imported"], expected)
        self.assertEqual(self.conn.execute(
            "SELECT id FROM relays WHERE submission_key IS NULL"
            " AND coalesce(sender_special, '') != 'system'").fetchall(), [(imported,)])

    def _answer_import(self, module, answers, **changes):
        created = self.conn.execute("SELECT coalesce(max(created_at), 0)+1"
                                    f" FROM relays WHERE project_id='{PROJECT}'").fetchone()[0]
        values = dict(created_at=created, sender=IMPL.seat_id, sender_role=IMPL.role,
                      team_instance_id=IMPL.team_instance_id, to=(PLANNER.seat_id,), cc=())
        values.update(changes)
        try:
            return self.imported(module, answers=answers, **values)
        except TypeError as error:
            self.fail(str(error))

    def _answer_targets(self, module):
        ids = []
        self.conn.execute("BEGIN IMMEDIATE")
        for i, (to, cc) in enumerate(((IMPL, OTHER), (OTHER, IMPL), (IMPL, OTHER))):
            relay = self.imported(module, created_at=100+i, to=(to.seat_id,), cc=(cc.seat_id,))
            ids.append(module.import_relay_step(self.conn, PROJECT, relay,
                                                marked_at_ms=self.clock+100))
        self.conn.commit()
        return ids

    def test_import_answers_marks(self):
        # Breaks: no marker or markers for other recipients (IA1/IA2).
        from relay_engine import imports, jcs
        first, second, parent = self._answer_targets(imports)
        relay = self._answer_import(imports, (first, second),
                                    parent_id=parent, parent_spelling="#3")
        before = self.tables()
        self.conn.execute("BEGIN IMMEDIATE")
        rid = imports.import_relay_step(self.conn, PROJECT, relay, marked_at_ms=self.clock+100)
        self.conn.commit()
        after = self.tables()
        for table, rows in before.items():
            expected = rows
            if table == "recipients":
                columns = [r[1] for r in self.conn.execute("PRAGMA table_info(recipients)")]
                expected = []
                for row in rows:
                    values = dict(zip(columns, row))
                    if values["relay_id"] in (first, second) and values["seat_id"] == IMPL.seat_id:
                        values["answered_by"] = rid
                    expected.append(tuple(values[c] for c in columns))
            self.assertEqual(after[table][:len(rows)], expected, table)
        expected_digest = hashlib.sha256(jcs.jcs_encode(
            {"import": "2.9.7", "header_sha256": "a"*64, "parent": parent,
             "answers": [first, second]})).hexdigest()
        self.assertEqual(self.relay(rid)["meta_sha256"], expected_digest)

    def test_import_answers_refusals(self):
        # Breaks: parent, opened or project guard removed (IA3/IA4/IA5).
        from relay_engine import imports, queries
        first, second, parent = self._answer_targets(imports)
        absent = self.submit(draft(to=OTHER.address))
        unopened = self.submit(draft(to=IMPL.address))
        foreign = self.submit(draft(to=IMPL.address), sender=FOREIGN)
        queries.read(self.conn, foreign.relay_id, IMPL.seat_id, self.clock+100,
                     foreign_release=lambda conn, target: True)
        # The foreign target has an opened sender row; only project can refuse it.
        self.assertIsNotNone(self.conn.execute("SELECT opened_at FROM recipients"
            " WHERE relay_id=? AND seat_id=?", (foreign.relay_id, IMPL.seat_id)).fetchone()[0])
        cases = [((foreign.relay_id,), {}), ((parent,), {"parent_id": parent,
                 "parent_spelling": "#3"}), ((first, first), {}), ((absent.relay_id,), {}),
                 ((unopened.relay_id,), {}), ([first], {}), ((7,), {})]
        message = ("the import answers must name earlier relays of this project that the sender "
                   "holds and has opened, each once and none its parent")
        for i, (answers, changes) in enumerate(cases):
            relay = self._answer_import(imports, answers, **changes)
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute(f"UPDATE projects SET name=? WHERE id='{PROJECT}'", ("caller-"+str(i),))
            before = self.tables()
            _, error = self.attempt(lambda: imports.import_relay_step(
                self.conn, PROJECT, relay, marked_at_ms=self.clock+100))
            self.assertIsInstance(error, ValueError, repr(error))
            self.assertEqual(str(error), message)
            self.assertEqual(self.tables(), before)
            self.assertTrue(self.conn.in_transaction)
            self.conn.rollback()

    def test_import_answers_rollback(self):
        # Breaks: swallow second marker fault or leave the first update behind (IA6).
        from relay_engine import imports
        first, second, _ = self._answer_targets(imports)
        relay = self._answer_import(imports, (first, second))
        original = submit._write_answered_by
        calls = []
        def fail_second(conn, target, sender, reply):
            calls.append(target)
            if len(calls) == 2:
                raise RuntimeError("fixture answer fault")
            return original(conn, target, sender, reply)
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.execute(f"UPDATE projects SET name='caller' WHERE id='{PROJECT}'")
        before = self.tables()
        with mock.patch.object(submit, "_write_answered_by", side_effect=fail_second):
            _, error = self.attempt(lambda: imports.import_relay_step(
                self.conn, PROJECT, relay, marked_at_ms=self.clock+100))
        self.assertIsInstance(error, RuntimeError, repr(error))
        self.assertEqual(str(error), "fixture answer fault")
        self.assertEqual(calls, [first, second])
        self.assertEqual(self.tables(), before)
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()


class TestAnswers(Store):
    def test_local_qualified_spelling(self):
        self.conn.execute("UPDATE projects SET name = 'local-name' WHERE id = ?", (PROJECT,))
        self.conn.commit()
        self.assertEqual(self.conn.execute(
            "SELECT name FROM projects WHERE id = ?", (PROJECT_Q,)).fetchone(), ("q",))
        target = self.submit(draft(to=IMPL.address))
        answered = self.submit(draft(to=IMPL.address))
        self._open(answered)
        written = self.submit(self._draft((answered.relay_id + "@local-name",),
                              parent=f"#{target.handle}@local-name"), sender=IMPL)
        self.assertEqual(self.relay(written.relay_id)["parent_id"], target.relay_id)
        self.assertEqual(self._marks([answered.relay_id]),
                         [(answered.relay_id, IMPL.seat_id, written.relay_id)])
        for field, raw in (
                ("PARENT", draft(parent="#999999@q")),
                ("PARENT", draft(parent=f"#{target.handle}@q")),
                ("ANSWERS", self._draft((answered.relay_id + "@q",), parent=f"#{target.handle}"))):
            with self.subTest(field=field):
                code = "E-" + field + "-UNKNOWN"
                exception = self.refused(code, raw, sender=IMPL)
                self.assertEqual(exception.cause, errors.error_for(
                    code, variant="foreign", **exception.params).cause)

    def _draft(self, answers, **kwargs):
        # Keep the existing draft helper untouched until C1 has run.
        data = draft(**kwargs)
        entries = b"".join(("ANSWERS: " + item + "\n").encode() for item in answers)
        return data.replace(b"NEEDS: ", entries + b"NEEDS: ", 1)

    def _admit(self, data, sender=IMPL, **kwargs):
        try:
            return self.submit(data, sender=sender, **kwargs), None
        except errors.EngineError as error:
            return None, error.code

    def _open(self, relay, sender=IMPL):
        from relay_engine import queries
        queries.read(self.conn, relay.relay_id, sender.seat_id, self.clock)

    def _marks(self, ids):
        return self.conn.execute("SELECT relay_id, coalesce(seat_id, special), answered_by"
                                 " FROM recipients WHERE relay_id IN (" +
                                 ",".join("?" for _ in ids) + ") ORDER BY relay_id, rowid",
                                 ids).fetchall()

    def test_answers_marks_each(self):
        # Breaks: CC excluded or a listed relay never marked (N1/N8).
        first = self.submit(draft(to=IMPL.address, cc=OTHER.address))
        second = self.submit(draft(to=OTHER.address, cc=IMPL.address))
        parent = self.submit(draft(to=IMPL.address, cc=OTHER.address))
        for relay in (first, second, parent):
            self._open(relay)
        ids = [r.relay_id for r in (first, second, parent)]
        before = self._marks(ids)
        reply, code = self._admit(self._draft(("#1", second.relay_id),
                                             to=PLANNER.address, parent=parent.relay_id))
        self.assertIsNone(code, code)
        self.assertEqual(self._marks(ids), [(rid, seat, reply.relay_id if seat == IMPL.seat_id
                                            else mark) for rid, seat, mark in before])

    def test_answers_refusals(self):
        # Breaks: opened/membership/parent/resolved-id duplicate checks removed (N2/N5/N6/N7).
        sent = self.submit(draft(to=IMPL.address))
        other = self.submit(draft(to=OTHER.address))
        authored = self.submit(draft(to=PLANNER.address), sender=IMPL)
        unopened = self.submit(draft(to=IMPL.address))
        foreign = self.submit(draft(to=FOREIGN.address), sender=FOREIGN)
        self._open(sent)
        cases = [(("#999",), None, "E-ANSWERS-UNKNOWN", 0),
                 ((foreign.relay_id,), None, "E-ANSWERS-UNKNOWN", 0),
                 ((other.relay_id,), None, "E-ANSWERS-NOT-ADDRESSED", 0),
                 ((authored.relay_id,), None, "E-ANSWERS-NOT-ADDRESSED", 0),
                 ((unopened.relay_id,), None, "E-ANSWERS-UNOPENED", 0),
                 ((sent.relay_id,), sent.relay_id, "E-ANSWERS-REPEATED", 0),
                 ((sent.relay_id, sent.relay_id), None, "E-ANSWERS-REPEATED", 1),
                 (("#1", sent.relay_id), None, "E-ANSWERS-REPEATED", 1)]
        for answers, parent, code, index in cases:
            data = self._draft(answers, to=PLANNER.address, parent=parent)
            line = [i for i, text in enumerate(data.splitlines(), 1)
                    if text.startswith(b"ANSWERS:")][index]
            self.refused(code, data, sender=IMPL, line=line)
            self.assertIsNone(self.conn.execute("SELECT id FROM relays WHERE draft_sha256=?",
                                               (hashlib.sha256(data).hexdigest(),)).fetchone())

    def test_answers_already_answered(self):
        # Breaks: an existing answered_by is overwritten (N11).
        target = self.submit(draft(to=IMPL.address))
        self._open(target)
        first = self.submit(draft(to=PLANNER.address, parent=target.relay_id), sender=IMPL)
        second, code = self._admit(self._draft((target.relay_id,), to=PLANNER.address))
        self.assertIsNone(code, code)
        self.assertNotEqual(first.relay_id, second.relay_id)
        self.assertEqual(self._marks([target.relay_id]),
                         [(target.relay_id, IMPL.seat_id, first.relay_id)])

    def test_answers_meta_digest(self):
        # Breaks: answers always or never enter the digest (N9/N10).
        from relay_engine import jcs
        target = self.submit(draft(to=IMPL.address))
        self._open(target)
        plain = draft(to=PLANNER.address)
        old = self.submit(plain, sender=IMPL)
        fields = dict(kind="SITREP", to=[PLANNER.address], cc=[], parent=None,
                      bundle="b1", verdict=None, needs="none", subject="s", refs=[],
                      findings=[], fixes=[], resolves=[])
        digest = hashlib.sha256(jcs.jcs_encode(fields)).hexdigest()
        self.assertEqual(self.relay(old.relay_id)["meta_sha256"], digest)
        reply, code = self._admit(self._draft(("#1",), to=PLANNER.address))
        self.assertIsNone(code, code)
        expected = hashlib.sha256(jcs.jcs_encode(dict(fields, answers=[target.relay_id]))).hexdigest()
        self.assertEqual(self.relay(reply.relay_id)["meta_sha256"], expected)
        self.assertNotEqual(expected, digest)

    def test_answers_operator(self):
        # Breaks: opened exemption is universal or absent (N3/N4).
        operator = SEATS["operator"]
        first = self.submit(draft(kind="QUESTION", to="operator", needs="answer"))
        second = self.submit(draft(kind="QUESTION", to="operator", needs="answer"))
        reply, code = self._admit(self._draft((second.relay_id,), parent=first.relay_id,
                                             to=PLANNER.address), sender=operator)
        self.assertIsNone(code, code)
        self.assertEqual(self._marks([first.relay_id, second.relay_id]),
                         [(rid, "operator", reply.relay_id) for rid in sorted(
                             [first.relay_id, second.relay_id])])
        unopened = self.submit(draft(to=IMPL.address))
        self.refused("E-ANSWERS-UNOPENED", self._draft((unopened.relay_id,),
                     to=PLANNER.address), sender=IMPL)
        self.refused("E-ANSWERS-NOT-ADDRESSED", self._draft((unopened.relay_id,),
                     to=PLANNER.address), sender=operator)

    def test_answers_replay(self):
        # Breaks: a replay re-admits or writes instead of returning the receipt.
        target = self.submit(draft(to=IMPL.address))
        self._open(target)
        data = self._draft((target.relay_id,), to=PLANNER.address)
        first, code = self._admit(data, submission_key="answers-replay")
        self.assertIsNone(code, code)
        before = self.conn.total_changes
        second, code = self._admit(data, submission_key="answers-replay")
        self.assertIsNone(code, code)
        self.assertEqual(second, first)
        self.assertEqual(self.conn.total_changes, before)


if __name__ == "__main__":
    unittest.main()


class TestRepositoryField(Store):
    """Breaks: wrong project/id/digest, out-of-lock lookup or writes on refusal."""
    @staticmethod
    def repo_draft(repo="bivpak", **kwargs):
        data = draft(kind="IMPL", needs="act", **kwargs)
        return data.replace(b"\n\n", ("\nREPO: " + repo + "\n\n").encode(), 1)

    def admit_repo(self, data, **kwargs):
        try:
            return self.submit(data, **kwargs)
        except (errors.EngineError, sqlite3.Error, AttributeError, KeyError) as exc:
            self.fail("repository filing must admit: " + str(exc))

    @staticmethod
    def legacy_fields(kind="SITREP", verdict=None, needs="none"):
        # Independent pre-A11 JCS oracle, deliberately without repository/answers.
        return dict(kind=kind, to=[PLANNER.address], cc=[], parent=None, bundle="b1",
                    verdict=verdict, needs=needs, subject="s", refs=[], findings=[],
                    fixes=[], resolves=[])

    def test_impl_act_without_repo_refused(self):
        # Breaks: missing REPO is admitted or refusal writes any non-refusal row.
        exc = self.refused("E-FIELD-REQUIRED", draft(kind="IMPL", needs="act"))
        self.assertEqual(exc.params["field"], "REPO")
        self.assertEqual(exc.params["rule"],
                         "an IMPL with NEEDS: act names the repository its go-ahead is for")

    def test_repo_admits_with_repository_id(self):
        from relay_engine import jcs
        admitted = self.admit_repo(self.repo_draft())
        row = self.relay(admitted.relay_id)
        self.assertEqual(row.get("repository_id", "missing"), "repo-1")
        fields = self.legacy_fields("IMPL", needs="act")
        old = hashlib.sha256(jcs.jcs_encode(fields)).hexdigest()
        expected = hashlib.sha256(jcs.jcs_encode(dict(fields, repository="repo-1"))).hexdigest()
        self.assertEqual(row["meta_sha256"], expected)
        self.assertNotEqual(row["meta_sha256"], old)

    def test_repo_refusals_write_one_row(self):
        self.conn.execute(f"INSERT INTO repositories (id, project_id, name) VALUES ('only-q', '{PROJECT_Q}', 'elsewhere')")
        self.conn.commit()
        cases = []
        for kind, needs, verdict in (("PLAN", "none", None), ("SITREP", "none", None),
                                     ("PLAN-REVIEW", "none", "approve"), ("IMPL", "none", None)):
            data = draft(kind=kind, needs=needs, verdict=verdict).replace(b"\n\n", b"\nREPO: bivpak\n\n", 1)
            cases.append((kind + needs, data, "E-FIELD-FORBIDDEN", {"field": "REPO", "rule": "REPO sits only on an IMPL with NEEDS: act"}))
        for value in ("/Users/x/repo", "Repo", "a" * 33):
            cases.append((value, self.repo_draft(value), "E-FIELD-SHAPE",
                          {"field": "REPO", "form": "[a-z0-9][a-z0-9-]{0,31}"}))
        for value in ("nope", "elsewhere"):
            cases.append((value, self.repo_draft(value), "E-REPO-UNKNOWN", {"value": value}))
        duplicate = self.repo_draft().replace(b"\n\n", b"\nREPO: bivpak\n\n", 1)
        cases.append(("duplicate", duplicate, "E-HEADER-DUPLICATE", {"field": "REPO"}))
        for label, data, code, params in cases:
            with self.subTest(case=label):
                field_line = len(data.split(b"\n\n", 1)[0].splitlines())
                exc = self.refused(code, data, line=field_line)
                for key, value in params.items():
                    self.assertEqual(exc.params[key], value)

    def test_repo_unknown_then_registered_admits(self):
        data = self.repo_draft("later")
        ctx = self.ctx(submission_key="repo-later")
        with self.assertRaises(errors.EngineError) as caught:
            submit.submit(self.conn, ctx, data)
        self.assertEqual(caught.exception.code, "E-REPO-UNKNOWN")
        self.conn.execute(f"INSERT INTO repositories (id, project_id, name) VALUES ('later-id', '{PROJECT}', 'later')")
        self.conn.commit()
        admitted = submit.submit(self.conn, ctx, data)
        self.assertEqual(self.relay(admitted.relay_id)["repository_id"], "later-id")

    def test_other_relays_keep_meta_digest(self):
        from relay_engine import jcs
        for kind, verdict in (("SITREP", None), ("PLAN", None), ("PLAN-REVIEW", "approve"), ("IMPL", None)):
            with self.subTest(kind=kind):
                admitted = self.submit(draft(kind=kind, verdict=verdict))
                fields = self.legacy_fields(kind, verdict)
                expected = hashlib.sha256(jcs.jcs_encode(fields)).hexdigest()
                self.assertEqual(self.relay(admitted.relay_id)["meta_sha256"], expected)

    def test_other_relays_store_no_repository(self):
        for kind, verdict in (("SITREP", None), ("PLAN", None), ("PLAN-REVIEW", "approve"), ("IMPL", None)):
            with self.subTest(kind=kind):
                admitted = self.submit(draft(kind=kind, verdict=verdict))
                self.assertIsNone(self.relay(admitted.relay_id).get("repository_id", "missing"))

    def test_repo_lookup_under_write_lock(self):
        trace = []
        self.conn.set_trace_callback(trace.append)
        self.addCleanup(self.conn.set_trace_callback, None)
        self.admit_repo(self.repo_draft())
        lookups = [i for i, sql in enumerate(trace) if "SELECT id FROM repositories WHERE project_id" in sql]
        self.assertTrue(lookups, trace)
        self.assertGreater(lookups[0], trace.index("BEGIN IMMEDIATE"))
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "repo-lock.sqlite3")
            conn = submit.open_store(path)
            other = sqlite3.connect(path, timeout=0)
            try:
                schema.init_v3(conn)
                platform_rows(conn)
                conn.execute("PRAGMA busy_timeout = 0")
                other.execute("BEGIN IMMEDIATE")
                locked_trace = []
                conn.set_trace_callback(locked_trace.append)
                try:
                    submit.submit(conn, self.ctx(), self.repo_draft())
                except errors.EngineError as exc:
                    self.assertEqual(exc.code, "E-STORE-BUSY")
                else:
                    self.fail("a held write lock must refuse")
                self.assertFalse(any("SELECT id FROM repositories WHERE project_id" in sql for sql in locked_trace), locked_trace)
            finally:
                other.rollback()
                other.close()
                conn.close()


class TestAdmissionOperatorContext(Store):
    def test_submit_context_operator_default_none(self):
        self.assertIsNone(self.ctx().operator)

    def test_submit_context_operator_is_typed(self):
        from relay_engine.api_principals import OperatorPrincipal

        with self.assertRaises(ValueError):
            replace(self.ctx(), operator="page")
        with self.assertRaises(ValueError):
            replace(self.ctx(), operator=type("Subclass", (OperatorPrincipal,), {})("page"))

    def test_submit_context_operator_passed_unread(self):
        from relay_engine.api_principals import OperatorPrincipal

        principal = OperatorPrincipal("page")
        observed = []
        def hook(_c, _a, _d, ctx):
            observed.append(ctx.operator)
        submit.submit(self.conn, replace(self.ctx(), operator=principal, after_admit=hook), draft())
        self.assertEqual(observed, [principal])
        self.assertIs(observed[0], principal)

    def test_system_relay_context_has_no_operator(self):
        from relay_engine.api_principals import OperatorPrincipal

        real = submit._admit
        def hook(c, _a, _d, ctx):
            submit.file_system_relay(c, ctx, draft(bundle="operator-system"))
        with mock.patch.object(submit, "_admit", wraps=real) as admit:
            submit.submit(self.conn, replace(self.ctx(), operator=OperatorPrincipal("page"),
                                             after_admit=hook), draft())
        system, = [call for call in admit.call_args_list if call.kwargs.get("_system")]
        self.assertIsNone(system.args[1].operator)

    def test_unreserved_commit_needs_no_seal(self):
        from contextlib import ExitStack
        from relay_engine import approval_seal, approvals

        with ExitStack() as stack:
            sealed = [stack.enter_context(mock.patch.object(
                approval_seal, name, side_effect=AssertionError(name)))
                for name in dir(approval_seal)
                if not name.startswith("_") and callable(getattr(approval_seal, name))]
            commit = stack.enter_context(mock.patch.object(approvals, "commit", wraps=approvals.commit))
            receipt = submit.submit(self.conn, replace(self.ctx(), after_admit=lambda *args: None),
                                    draft())
        commit.assert_called_once_with(self.conn)
        for spy in sealed:
            spy.assert_not_called()
        self.assertIsNotNone(self.relay(receipt.relay_id))

    def test_recording_hook_without_chain_refuses_by_engine(self):
        from relay_engine import approval_seal, approvals, slips

        def hook(c, _a, _d, ctx):
            approvals.record(c, PROJECT, "slip-revoked", {"slip_id": "fixture"},
                             custody=ctx.hook_state)
        ctx = replace(self.ctx(), after_admit=hook, after_rollback=slips.after_rollback,
                      after_admit_writes=frozenset({"authority_events"}))
        with (mock.patch.object(approval_seal, "reserve") as reserve,
              self.assertRaises(errors.EngineError) as caught):
            submit.submit(self.conn, ctx, draft())
        reserve.assert_not_called()
        self.assertEqual(caught.exception.code, "E-AUTHORITY-STORE-REVERTED")
        self.assertIsInstance(caught.exception.__cause__, approvals.RecordsFault)
        self.assertEqual(caught.exception.__cause__.cause, "authority.chain-missing")
        self.assertIsNone(caught.exception.reservation)
        self.assertEqual(self.conn.execute("SELECT code FROM refusals").fetchall(),
                         [("E-AUTHORITY-STORE-REVERTED",)])
        for table in ("relays", "slips", "slip_events", "authority_events"):
            self.assertEqual(self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone(), (0,))
