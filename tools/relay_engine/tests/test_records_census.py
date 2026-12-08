"""Records writer and commit censuses (r9 L828, L892, L910)."""

import ast
import copy
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import unittest
from unittest import mock

from relay_engine import approval_seal, approvals, claims, restore_cancel, schema, slips
from relay_engine.tests import test_merges as merge_cases
from relay_engine.tests import test_records_claims as claim_cases
from relay_engine.tests import test_records_restore as restore_cases
from relay_engine.tests import test_records_slips as slip_cases
from relay_engine.tests.records_support import ActJobStandIn, StoreSteps
from relay_engine.tests.test_claims import SECOND
from relay_engine.tests.test_submit import IMPL, ORCH, PROJECT


_ENGINE = Path(__file__).resolve().parents[1]
_WRITES = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}
_TABLES = {name for name, owner in schema.TABLE_OWNERS.items()
           if owner == "authority" and name != "authority_events"}

# Remove each table when its first writer and census turn land together.
# Task 11 removes this staging set and restores the full equality.
_TABLES_WITHOUT_WRITERS = {
    "waiver_findings", "apply_outcomes",
}


class _ObservedConnection(sqlite3.Connection):
    """Observe preparation without dropping the writer's installed guard."""

    observation = None
    guard = None
    trace = None
    observe_trace = None

    def set_trace_callback(self, callback):
        self.trace = callback
        super().set_trace_callback(self._trace if self.observe_trace else callback)

    def _trace(self, sql):
        if self.trace is not None:
            self.trace(sql)
        self.observe_trace(sql)

    def set_authorizer(self, callback):
        self.guard = callback
        super().set_authorizer(
            self._observe if self.observation is not None else callback)

    def _observe(self, action, table, column, database, trigger):
        result = (sqlite3.SQLITE_OK if self.guard is None else
                  self.guard(action, table, column, database, trigger))
        if result == sqlite3.SQLITE_OK and action in _WRITES and database == "main":
            self.observation.add((table, self.in_transaction))
        return result

    @contextmanager
    def observe(self):
        self.observation = set()
        self.set_authorizer(self.guard)
        try:
            yield self.observation
        finally:
            self.observation = None
            self.set_authorizer(self.guard)


def _rows(conn):
    with closing(conn.execute(
        "SELECT project_id, chain_id, number, kind FROM authority_events ORDER BY rowid"
    )) as cursor:
        return cursor.fetchall()


class RecordsCensusTests(unittest.TestCase):
    def fixture(self, cls):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    @contextmanager
    def census(self, conn, kinds, tables):
        self.assertFalse(conn.in_transaction)
        before = _rows(conn)
        reservations = []
        reserve = approval_seal.reserve

        def reserved(project, chain, **fields):
            number = reserve(project, chain, **fields)
            reservations.append((project, chain, number, fields["kind"],
                                 fields["transaction"], fields.get("declared_kinds")))
            return number

        commits = []
        def trace(sql):
            if sql.strip().upper() == "COMMIT":
                commits.append(sql)

        with conn.observe() as writes, mock.patch.object(approval_seal, "reserve", reserved):
            conn.observe_trace = trace
            conn.set_trace_callback(conn.trace)
            try:
                yield
            finally:
                conn.observe_trace = None
                conn.set_trace_callback(conn.trace)
        self.assertFalse(conn.in_transaction)
        self.assertEqual(len(commits), 1, "the writes and events must share a commit")
        self.assertEqual({table for table, _ in writes if table in _TABLES}, set(tables))
        self.assertFalse({table for table, active in writes
                          if table in _TABLES | {"authority_events"} and not active})
        after = _rows(conn)
        self.assertEqual(after[:len(before)], before)
        added = after[len(before):]
        self.assertEqual(tuple(row[3] for row in added), kinds)
        if kinds == ("chain-start",):
            self.assertEqual(reservations, [])
            self.assertEqual(added[0][2], 0)
        else:
            self.assertEqual([row[:4] for row in reservations], added)
            if reservations:
                self.assertEqual(len({row[4] for row in reservations}), 1)
                self.assertEqual(reservations[0][5], kinds)
                self.assertTrue(all(row[5] is None for row in reservations[1:]))

    def test_every_authority_write_records_an_event(self):
        connect = sqlite3.connect

        def observed(*args, **kwargs):
            # An authorizer sees statement preparation, not cached executions.
            return connect(*args, **{**kwargs, "factory": _ObservedConnection,
                                     "cached_statements": 0})

        seen = set()
        @contextmanager
        def turn(case, kinds, *tables):
            with self.census(case.conn, kinds, tables):
                yield
            seen.update(tables)

        with mock.patch.object(sqlite3, "connect", observed):
            case = self.fixture(claim_cases.ClaimRecordsTests)
            request = case.ask("plan", case.go(), case.plan)
            with turn(case, ("claim-recorded",), "verification_requests"):
                claim = case.answer(request, "approve", case.plan)
            with turn(case, ("verification-approved",), "verification_answers"):
                case.send_reply(claim)
            with turn(case, ("verification-objected",), "verification_answers"):
                case.send_reply(claim, verdict="must-revise")
            _, pending = case.claim()
            with turn(case, ("waiver",), "waivers"):
                case.waive(pending)
            with turn(case, ("reviewer-assigned",), "reviewer_assignments"):
                claims.assign_reviewer(case.conn, "t1", SECOND.seat_id, "operator",
                                       case.clock, surface="page")
            case.doCleanups()

            case = self.fixture(slip_cases.RecordsSlipTests)
            _, plan, _ = case.build(design=False, issue=False)
            with turn(case, ("slip-issued",), "slips", "slip_events"):
                first = case.issue(plan)
            with turn(case, ("branch-bound",), "branch_bindings"):
                outcome = ActJobStandIn(case).act(
                    IMPL.seat_id, slips.Effect("commit", "repo-1", "work"), case.clock)
                self.assertEqual(outcome.outcome, "allow")
            case.plan.write_bytes(b"plan Y\n")
            last_claim = case.answer(case.ask("plan", plan, case.plan), "approve", case.plan)
            case.verify(last_claim)
            with turn(case, ("slip-issued",), "slips", "slip_events"):
                last = case.issue(last_claim)
            self.assertEqual(case.state(case.issued(first)), "ended")
            with turn(case, ("slip-revoked",), "slips", "slip_events"):
                case.revoke(case.issued(last))
            issued = case.issue(last_claim)
            job = "records-census"
            predecessor = (case.chain, case.events()[-1].number)
            with turn(case, (), "slips", "slip_events", "cross_project_allows", "restore_cancels"):
                cut = restore_cancel.cancel_all(case.conn, PROJECT, job, case.clock)
            self.assertIn(case.issued(issued), cut.revoked)
            # Observe a mint using the same job, on the same row, before release.
            with turn(case, ("chain-start",), "approval_chains"):
                case.conn.execute("BEGIN IMMEDIATE").close()
                try:
                    chain = approvals.mint_chain(case.conn, PROJECT, predecessor=predecessor, job_id=job)
                    event, = approvals.events_after(case.conn, PROJECT, chain, -1)
                    self.assertEqual(event.payload["restore_cancel"], {
                        "job_id": job, "cut_handle": cut.cut_handle, "held_at": case.clock,
                    })
                    case.conn.execute("COMMIT").close()
                finally:
                    if case.conn.in_transaction:
                        case.conn.rollback()
            case.doCleanups()

            case = self.fixture(slip_cases.RecordsSlipTests)
            _, claim, _ = case.build(design=False, issue=False)
            restore_cancel.cancel_all(case.conn, PROJECT, job, case.clock)
            with turn(case, ("restore-refused",), "restore_refusals"):
                case.issue(claim)
            with turn(case, ("restore-released",), "restore_cancels"):
                restore_cancel.release(case.conn, PROJECT, "operator", case.clock, surface="page")
            case.doCleanups()

            case = self.fixture(merge_cases.TestMergeClaims)
            with turn(case, ("claim-recorded",), "merge_claims", "verification_requests"):
                claim = case.merge_claim()
            from relay_engine import merges
            with turn(case, ("merge-requested",), "merge_requests", "merge_intents", "slips", "slip_events"):
                case.request_merge(claim)
            pending = case.merge_claim(pr=case.pr + 1, target="main")
            with turn(case, ("merge-requested",), "merge_requests"):
                case.request_merge(pending)
            ended, = case.live_merge_slips()
            with turn(case, ("merge-claim-closed",), "merge_claims", "slips", "slip_events"):
                merges.pr_closed(case.conn, ORCH.seat_id, claim, case.clock)
            with turn(case, ("merge-target-changed",), "merge_alarms"):
                self.assertEqual(case.report_landed(ended, "main"), "alarm-only")
            _, live = case.report_slip(pr=case.pr + 2)
            with turn(case, ("merge-claim-closed", "merge-target-changed"),
                      "merge_claims", "slips", "slip_events", "merge_alarms"):
                self.assertEqual(case.report_landed(live, "main"), "consumed-target-changed")
            case.doCleanups()

            permission = self.fixture(restore_cases.TestPermissionRecords).permission()
            for relay in ("always", "once", "deny", "stale"):
                permission.new(relay)
            with turn(permission, ("xproject-allowed",), "cross_project_allows", "cross_project_outcomes"):
                permission.answers("always", "always", facts=permission.unread)
            with turn(permission, ("xproject-allowed",), "cross_project_decisions", "cross_project_outcomes"):
                permission.answers("once", "once", expected_allow_revision=1)
            with turn(permission, ("xproject-denied",), "cross_project_decisions", "cross_project_outcomes"):
                permission.answers("deny", "deny", expected_allow_revision=1)
            with turn(permission, ("xproject-revoked",), "cross_project_allows", "cross_project_outcomes"):
                permission.revoke()
            with turn(permission, ("xproject-refused",), "cross_project_outcomes"):
                permission.answers("stale", "always", expected_allow_revision=1)
        self.assertLessEqual(_TABLES_WITHOUT_WRITERS, _TABLES)
        self.assertEqual(seen, _TABLES - _TABLES_WITHOUT_WRITERS)

    def test_reserving_commits_go_through_approvals_commit(self):
        tree = _read_tree()
        self.assertEqual(_raw_record_commits(tree), [])
        # Inject the bypass at the original commit site, not into an alternate
        # copy of the owner's setup or into the underlying commit primitive.
        cases = (
            ("slips", "revoke", 0, 'conn.execute("COMMIT")'),
            ("submit", "_admit", 0, "conn.execute('COMMIT')"),
            ("records_support", "ActJobStandIn.act", 0, "conn.commit()"),
            ("act_lookup", "ActJob.run", 0, "conn.commit()"),
            ("submit", "submit", 0, "conn.executescript('SELECT 1')"),
            ("api_submit", "_FollowUpJob.run", 0, "conn.commit()"),
            ("slips", "revoke", 1, "conn.commit()"),
            ("records_support", "ActJobStandIn.act", 1, "conn.commit()"),
            ("records_support", "StoreSteps.graceful_stop", 0, "conn.commit()"),
            ("records_support", "StoreSteps._restore", 0, "conn.commit()"),
            ("api_writer", "_commit_sender", 0, 'conn.execute("COMMIT")'),
            ("api_writer", "StoreWriter._run_transfer", 1, 'conns[sender].execute("COMMIT")'),
        )
        for module, name, occurrence, replacement in cases:
            with self.subTest(module=module, name=name, occurrence=occurrence):
                mutated = _changed_commit(tree, module, name, occurrence, replacement)
                self.assertEqual([site[:2] for site in _raw_record_commits(mutated)],
                                 [(module, name)])
        for spelling in ("conn.execute('COMMIT')", 'conn.execute("COMMIT")',
                         "conn.commit()", "with conn:\n    pass",
                         "conn.executescript('SELECT 1')"):
            with self.subTest(spelling=spelling):
                tail = "\n".join("    " + line for line in spelling.splitlines())
                snippets = {"controls": ast.parse(
                    "def reserving(conn):\n    approvals.record(conn, project, kind, payload)\n"
                    + tail + "\ndef independent(conn):\n" + tail
                )}
                self.assertEqual([site[:2] for site in _raw_record_commits(snippets)],
                                 [("controls", "reserving")])

        # Exercise the Store stand-in's real pass with an open reservation.
        # A source-only positive could miss a drain aimed at the new chain.
        case = self.fixture(slip_cases.RecordsSlipTests)
        conn = case.conn
        predecessor = approval_seal.current_chain(PROJECT)
        conn.execute("BEGIN IMMEDIATE").close()
        try:
            number = approvals.record(conn, PROJECT, "slip-revoked", {"slip_id": "fixture-slip"})
        finally:
            conn.rollback()
        with (mock.patch.object(approval_seal, "drain", wraps=approval_seal.drain) as drain,
              mock.patch.object(approvals, "commit", wraps=approvals.commit) as commit):
            successor = StoreSteps(case).new_folder_pass(PROJECT, "records-census-pass", case.clock)
        commit.assert_called_once_with(conn)
        drain.assert_called_once_with(PROJECT, predecessor, through=number)
        self.assertEqual(approval_seal.rendered_through(PROJECT, predecessor), number)
        self.assertEqual(approval_seal.current_chain(PROJECT), successor)
        self.assertIn((PROJECT, predecessor, number, "void"), _rows(conn))
        with closing(conn.execute("SELECT subkind FROM lifecycle_outbox")) as cursor:
            self.assertEqual(cursor.fetchall(), [("settlement_undone",)])

    def test_settling_writers_note_their_chain(self):
        tree = _read_tree()
        self.assertEqual(_unnoted_settlements(tree), [])
        mutated = _read_tree()
        for module, name, body in _functions(mutated):
            if (module, name) == ("records_support", "StoreSteps._settle"):
                class WithoutNote(ast.NodeTransformer):
                    def visit_Expr(self, node):
                        if _callee(node.value) == "approvals.note_settlement":
                            return None
                        return self.generic_visit(node)

                WithoutNote().visit(body)
                break
        else:
            self.fail("Store 5c turn is missing from the census")
        self.assertEqual(_unnoted_settlements(mutated), [("records_support", "StoreSteps._settle")])


def _read_tree():
    paths = sorted(_ENGINE.rglob("*.py"))
    return {
        ".".join(p.relative_to(_ENGINE).with_suffix("").parts): ast.parse(
            p.read_text(encoding="utf-8"), filename=str(p))
        for p in paths if p.relative_to(_ENGINE).parts[0] not in {"tests", "generated"}
    } | {"records_support": ast.parse(
        (_ENGINE / "tests" / "records_support.py").read_text(encoding="utf-8"))}


def _functions(tree):
    def descend(nodes, prefix=""):
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield prefix + node.name, node
            elif isinstance(node, ast.ClassDef):
                yield from descend(node.body, prefix + node.name + ".")
    for module, source in tree.items():
        for name, node in descend(source.body):
            yield module, name, node


def _nodes(function):
    def descend(node):
        yield node
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                yield from descend(child)
    return sorted(descend(function), key=lambda n: (getattr(n, "lineno", 0),
                                                     getattr(n, "col_offset", 0)))


def _callee(node):
    if not isinstance(node, ast.Call):
        return ""
    fun = node.func
    if isinstance(fun, ast.Name):
        return fun.id
    if isinstance(fun, ast.Attribute) and isinstance(fun.value, ast.Name):
        return f"{fun.value.id}.{fun.attr}"
    return ""


def _sql_commit(node):
    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
        return False
    words = node.value.strip().rstrip(";").upper().split()
    return bool(words and words[0] in ("COMMIT", "END"))


def _raw_commit(node):
    if isinstance(node, (ast.With, ast.AsyncWith)):
        # A context manager commits on exit. Only bare connection contexts
        # are relevant here, not closing(conn), locks, or transaction guards.
        return any(isinstance(item.context_expr, ast.Name)
                   and item.context_expr.id in {"conn", "connection"} for item in node.items)
    if not isinstance(node, ast.Call):
        return False
    if isinstance(node.func, ast.Attribute):
        if node.func.attr == "executescript":
            # CPython sqlite3 can commit a pending turn before the script.
            return True
        if node.func.attr == "commit":
            return _callee(node) != "approvals.commit"
        if node.func.attr == "execute":
            return bool(node.args and _sql_commit(node.args[0]))
    return _callee(node) == "_execute" and len(node.args) > 1 and _sql_commit(node.args[1])


def _record_openers(entries):
    # Cross a delegation boundary for open turns, but not a callee-owned
    # transaction already closed by approvals.commit.
    openers = {("approvals", name) for name in ("record", "void_own_open", "settle_open")}
    # The Engine callbacks and the transfer job are injected, not imports of
    # the eventual writer. Include their explicit invocation boundaries.
    openers |= {("approval_seal", "reserve"),
                ("submit", "_run_hook"), ("submit", "_run_after_rollback")}
    while True:
        added = set()
        for module, name, nodes in entries:
            if not any(_callee(n) in {"approvals.commit", "_commit_sender"} for n in nodes):
                if any(_target(module, n) in openers for n in nodes):
                    added.add((module, name))
        if added <= openers:
            return openers
        openers |= added


def _target(module, node):
    callee = _callee(node)
    owner, sep, name = callee.partition(".")
    return (owner, name) if sep else (module, owner)


def _opens_transfer(module, name, node):
    return (module == "api_writer" and name.endswith("._run_transfer")
            and isinstance(node, ast.Call) and ast.unparse(node.func) == "request.job.run")


def _raw_record_commits(tree):
    entries = [(module, name, _nodes(body)) for module, name, body in _functions(tree)]
    openers = _record_openers(entries)
    findings = []
    for module, name, nodes in entries:
        if (module, name) == ("approvals", "commit"):
            # This primitive is precisely the permitted SQL commit boundary.
            continue
        can_open = any(_target(module, node) in openers
                       or _writes_void(node) or _opens_transfer(module, name, node)
                       for node in nodes)
        # The sender helper's caller holds the open turn.
        can_open |= (module, name) == ("api_writer", "_commit_sender")
        if can_open:
            findings.extend((module, name, node.lineno) for node in nodes if _raw_commit(node))
    return findings


def _changed_commit(tree, module, name, occurrence, replacement):
    mutated = copy.deepcopy({module: tree[module]})
    function, = (node for m, n, node in _functions(mutated) if n == name)
    candidates = [node for node in _nodes(function)
                  if _callee(node) in {"approvals.commit", "_commit_sender"}]
    original = candidates[occurrence]

    class Bypass(ast.NodeTransformer):
        def visit_Call(self, node):
            if node is original:
                return ast.copy_location(ast.parse(replacement, mode="eval").body, node)
            return self.generic_visit(node)

    Bypass().visit(function)
    return tree | mutated


def _writes_void(node):
    return (_callee(node) == "_write_event" and len(node.args) >= 5
            and isinstance(node.args[4], ast.Constant) and node.args[4].value == "void")


def _unnoted_settlements(tree):
    findings = []
    for module, name, body in _functions(tree):
        nodes = _nodes(body)
        site = (module, name)
        if site == ("approvals", "void_own_open"):
            # Direct voids and notices are attributed before returning to
            # the caller; it need not repeat the note in its own turn.
            note = next((n for n in nodes if _callee(n) == "note_settlement"), None)
            writes = [n for n in nodes if _writes_void(n)
                      or _callee(n) == "lifecycle_outbox.append_settlement_row"]
            if note is None or any(n.lineno < note.lineno for n in writes):
                findings.append(site)
            continue
        if site in {("approvals", "commit"), ("approvals", "settle_open")}:
            # commit flushes notices already attributed to its turn;
            # settle_open hands responsibility back to Store before commit.
            continue
        pending = set()
        noted = set()
        for node in nodes:
            call = _callee(node)
            if (call in {"lifecycle_outbox.append_settlement_row", "approvals.settle_open"}
                    or _writes_void(node)):
                if node.args:
                    pending.add(ast.unparse(node.args[0]))
            elif call == "approvals.note_settlement" and node.args:
                noted.add(ast.unparse(node.args[0]))
            elif call == "approvals.commit" or _raw_commit(node):
                if pending - noted:
                    findings.append(site)
                    break
                pending.clear()
                noted.clear()
    return findings
