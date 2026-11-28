"""Task 4's admission and reservation ownership at real hook boundaries."""

from contextlib import ExitStack, closing
from dataclasses import replace
import os
import sqlite3
import subprocess
import sys
import unittest
from unittest import mock

from relay_engine import api_writer, approval_seal, approvals, errors, lifecycle_outbox, slips, store_layout, submit
from relay_engine.tests import records_seal, test_api_writer as writer_fixture
from relay_engine.tests.records_support import RecordsStore
from relay_engine.tests.test_submit import draft


VOID_CLOCK_MS = 1_700_000_123_456


def assert_committed_notice(case, conn, project, chain, entry):
    rows = conn.execute(
        "SELECT position, subkind, occasion, chain_id, runtime_instance_id, committed_at_ms "
        "FROM lifecycle_outbox WHERE project_id=? AND transaction_ordinal=?",
        (project, entry.transaction)).fetchall()
    case.assertEqual([row[1:] for row in rows],
                     [("settlement_undone", "running", chain, entry.runtime_instance_id, VOID_CLOCK_MS)])
    case.assertEqual(conn.execute(
        "SELECT event_index, number, kind, subject FROM lifecycle_outbox_events "
        "WHERE project_id=? AND position=? ORDER BY event_index", (project, rows[0][0])).fetchall(),
        [(1, entry.number, entry.kind, entry.subject)])


class RecordsCustodyTests(unittest.TestCase):
    def setUp(self):
        self.store = RecordsStore()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()
        self.conn = self.store.conn
        self.ctx = self.store.ctx()
        self.project = self.ctx.sender.project_id
        self.chain = approval_seal.current_chain(self.project)
        self.path = self.conn.execute("PRAGMA database_list").fetchone()[2]

    def record(self, conn, ctx=None):
        kw = {} if ctx is None else {"custody": ctx.hook_state}
        return approvals.record(conn, self.project, "slip-revoked",
                                {"slip_id": "fixture-slip"}, **kw)

    def seed(self):
        self.conn.execute("BEGIN IMMEDIATE").close()
        try:
            number = self.record(self.conn)
            entry, = approval_seal.reservations_above(self.project, self.chain, number - 1)
            return entry
        finally:
            self.conn.rollback()

    def run_admission(self, hook, recover=None):
        ctx = replace(self.ctx, after_admit=hook,
                      after_rollback=slips.after_rollback if recover is None else recover,
                      after_admit_writes=frozenset({"authority_events"}))
        return submit.submit(self.conn, ctx, draft(to="v3-engine.implementer"))

    def rows(self):
        return [(e.number, e.kind) for e in approvals.events_after(
            self.conn, self.project, self.chain, -1)]

    def test_approvals_imports_no_writer(self):
        run = subprocess.run([sys.executable, "-c",
            "import sys; import relay_engine.approvals; "
            "assert not {'relay_engine.api_writer', 'relay_engine.api_submit'} & sys.modules.keys()"],
            capture_output=True, check=False)
        self.assertEqual(run.returncode, 0, run.stderr.decode())

    def test_record_publishes_token_before_reserve(self):
        reserve = approval_seal.reserve
        def hook(conn, _a, _d, ctx):
            def check(*args, **kwargs):
                self.assertEqual(ctx.hook_state.token, approvals.AttemptToken(
                    self.project, self.chain, kwargs["transaction"]))
                return reserve(*args, **kwargs)
            with mock.patch.object(approval_seal, "reserve", side_effect=check) as spy:
                self.record(conn, ctx)
                spy.assert_called_once()
        self.run_admission(hook)

    def test_hook_record_checks_the_holder_ledger_path(self):
        def hook(conn, _a, _d, ctx):
            self.assertEqual(ctx.hook_state.ledger_path, self.path)
            with self.assertRaises(AttributeError):
                ctx.hook_state.ledger_path = self.path + ".other"
            self.assertEqual(ctx.hook_state.ledger_path, self.path)
            self.record(conn, ctx)
        self.run_admission(hook)
        self.assertEqual(self.rows()[-1][1], "slip-revoked")

    def test_local_admission_commits_the_holder_turn(self):
        older = self.seed()
        holders = []
        def hook(conn, _a, _d, ctx):
            holders.append(ctx.hook_state)
            self.record(conn, ctx)
        append = lifecycle_outbox.append_settlement_row
        def checked_append(conn, **kwargs):
            self.assertNotIn(conn, submit._HOOK_FRAMES)
            self.assertTrue(conn.in_transaction)
            return append(conn, **kwargs)
        with (mock.patch.object(lifecycle_outbox, "append_settlement_row",
                                side_effect=checked_append) as spy,
              mock.patch.object(approvals, "_at_ms", return_value=VOID_CLOCK_MS),
              mock.patch.object(approval_seal, "drain")):
            receipt = self.run_admission(hook)
        self.assertEqual(self.conn.execute("SELECT id FROM relays").fetchone(),
                         (receipt.relay_id,))
        self.assertEqual(self.rows()[-2:], [(older.number, "void"),
                                          (older.number + 1, "slip-revoked")])
        spy.assert_called_once()
        notice = spy.call_args.kwargs
        self.assertEqual((notice["transaction_ordinal"], notice["chain_id"],
                          notice["outcome"], notice["occasion"]),
                         (older.transaction, self.chain, "undone", "running"))
        assert_committed_notice(self, self.conn, self.project, self.chain, older)
        self.assertEqual(approvals._marks[holders[0].token.ordinal].outcome, "committed")

    def check_local_recovery(self, path):
        older = self.seed()
        observed = []
        operations = []
        commits = []
        execute = approvals._execute
        guard = submit._LocalGuarded.guard
        append_row = lifecycle_outbox.append_settlement_row
        def checked_execute(conn, sql, args=()):
            if sql == "COMMIT":
                commits.append(sql)
                if path == "C" and len(commits) == 1:
                    raise sqlite3.OperationalError("fixture failed SQL COMMIT")
            return execute(conn, sql, args)
        def checked_guard(guarded, authorize, progress=None):
            def spy(action, table, *args):
                operations.append((action, table))
                return authorize(action, table, *args)
            return guard(guarded, spy, progress=progress)
        def checked_append(conn, **kwargs):
            self.assertNotIn(conn, submit._HOOK_FRAMES)
            self.assertTrue(conn.in_transaction)
            return append_row(conn, **kwargs)
        def hook(conn, _a, _d, ctx):
            observed.append(ctx.hook_state)
            self.record(conn, ctx)
            if path == "H":
                raise ValueError("fixture hook failure")
        def recover(conn, ctx):
            self.assertIn(conn, submit._HOOK_FRAMES)
            self.assertIs(ctx.hook_state, observed[0])
            answer = slips.after_rollback(conn, ctx)
            self.assertEqual(answer, "voided")
            return answer
        with (mock.patch.object(approval_seal, "drain"),
              mock.patch.object(approvals, "_at_ms", return_value=VOID_CLOCK_MS),
              mock.patch.object(approvals, "_execute", side_effect=checked_execute),
              mock.patch.object(submit._LocalGuarded, "guard", new=checked_guard),
              mock.patch.object(lifecycle_outbox, "append_settlement_row",
                                side_effect=checked_append) as append,
              self.assertRaises(errors.EngineError) as failed):
            self.run_admission(hook, recover)
        self.assertEqual(failed.exception.code, "E-ADMISSION-HOOK" if path == "H" else "E-ADMISSION-COMMIT")
        self.assertTrue(operations)
        writes = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}
        self.assertFalse([(action, table) for action, table in operations
                          if action == sqlite3.SQLITE_PRAGMA or
                          (action in writes and table in ("lifecycle_outbox", "lifecycle_outbox_events"))])
        self.assertEqual(self.rows()[-2:], [(older.number, "void"), (older.number + 1, "void")])
        self.assertEqual([call.kwargs["transaction_ordinal"] for call in append.call_args_list],
                         [older.transaction] if path == "H" else [older.transaction, older.transaction])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM lifecycle_outbox WHERE transaction_ordinal=?",
            (observed[0].token.ordinal,)).fetchone(), (0,))
        assert_committed_notice(self, self.conn, self.project, self.chain, older)

    def test_local_recovery_voids_under_the_guard(self):
        for path in ("H", "C"):
            with self.subTest(path=path):
                self.check_local_recovery(path)

    def test_close_transaction_refusal_takes_path_h(self):
        holder = []
        failure = sqlite3.OperationalError("fixture precommit")
        close = approvals.close_transaction
        calls = []
        def hook(conn, _a, _d, ctx):
            holder.append(ctx.hook_state)
            self.record(conn, ctx)
        def fail_once(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise failure
            return close(*args, **kwargs)
        with (mock.patch.object(approvals, "close_transaction", side_effect=fail_once),
              mock.patch.object(approval_seal, "drain"),
              self.assertRaises(errors.EngineError) as caught):
            self.run_admission(hook)
        self.assertEqual(caught.exception.code, "E-ADMISSION-HOOK")
        self.assertNotIn(holder[0].token.ordinal, approvals._marks)
        self.assertEqual(self.rows()[-1][1], "void")
        for table in ("relays", "lifecycle_outbox"):
            self.assertEqual(self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone(), (0,))

    def test_new_answer_codes_registered(self):
        from relay_engine import strings

        for suffix in ("store-reverted", "reservation-unresolved"):
            with self.subTest(suffix=suffix):
                self.assertEqual(slips.ANSWER_CODES["authority." + suffix], "held")
                code = "E-AUTHORITY-" + suffix.upper()
                self.assertTrue(strings._is_code(code))
                self.assertIn(self.project, errors.error_for(code, project=self.project).cause)

    def test_local_commit_raise_takes_path_h(self):
        older = self.seed()
        append = lifecycle_outbox.append_settlement_row
        failed = []
        def fail_once(conn, **kwargs):
            if not failed:
                failed.append(True)
                raise ValueError("append before COMMIT")
            return append(conn, **kwargs)
        with (mock.patch.object(lifecycle_outbox, "append_settlement_row", side_effect=fail_once),
              mock.patch.object(approval_seal, "drain"),
              self.assertRaises(errors.EngineError) as caught):
            self.run_admission(lambda conn, _a, _d, ctx: self.record(conn, ctx))
        self.assertEqual(caught.exception.code, "E-ADMISSION-HOOK")
        self.assertEqual(self.rows()[-2:], [(older.number, "void"), (older.number + 1, "void")])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM relays").fetchone(), (0,))
        self.assertEqual(self.conn.execute(
            "SELECT transaction_ordinal FROM lifecycle_outbox").fetchall(), [(older.transaction,)])

    def test_commit_refused_only_before_commit(self):
        holder = submit.HookState(ledger_path=self.path)
        older = self.seed()
        self.conn.execute("BEGIN IMMEDIATE").close()
        try:
            self.record(self.conn, replace(self.ctx, hook_state=holder))
            for error in (sqlite3.OperationalError("append"), sqlite3.IntegrityError("append")):
                with (mock.patch.object(lifecycle_outbox, "append_settlement_row", side_effect=error),
                      self.assertRaises(approvals.CommitRefused) as caught):
                    approvals.commit(self.conn, transaction=holder.token)
                self.assertIs(caught.exception.__cause__, error)
                self.assertTrue(self.conn.in_transaction)
        finally:
            self.conn.rollback()
            approvals.end_turn(holder, "discarded")
        self.assertEqual(self.rows(), [(0, "chain-start")])
        self.assertNotIn(holder.token, approvals._attempts)
        self.assertIn(older.number, [r.number for r in
                                    approval_seal.reservations_above(self.project, self.chain, 0)])

    def test_sqlite_append_errors_take_path_h(self):
        append = lifecycle_outbox.append_settlement_row
        for failure in (sqlite3.OperationalError("append"), sqlite3.IntegrityError("append")):
            with self.subTest(failure=type(failure).__name__):
                older = self.seed()
                failed = []
                def fail_once(conn, **kwargs):
                    if not failed:
                        failed.append(True)
                        raise failure
                    return append(conn, **kwargs)
                with (mock.patch.object(lifecycle_outbox, "append_settlement_row", side_effect=fail_once),
                      mock.patch.object(approval_seal, "drain"),
                      self.assertRaises(errors.EngineError) as caught):
                    self.run_admission(lambda conn, _a, _d, ctx: self.record(conn, ctx))
                self.assertEqual(caught.exception.code, "E-ADMISSION-HOOK")
                self.assertEqual(self.rows()[-2:], [(older.number, "void"), (older.number + 1, "void")])
                self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM relays").fetchone(), (0,))
                self.assertEqual(self.conn.execute(
                    "SELECT transaction_ordinal FROM lifecycle_outbox ORDER BY position").fetchall()[-1],
                    (older.transaction,))

    def test_sql_commit_operational_error_takes_path_c(self):
        execute = approvals._execute
        failed = []
        def fail_once(conn, sql, args=()):
            if sql == "COMMIT" and not failed:
                failed.append(True)
                raise sqlite3.OperationalError("COMMIT")
            return execute(conn, sql, args)
        with (mock.patch.object(approvals, "_execute", side_effect=fail_once),
              mock.patch.object(approval_seal, "drain"),
              self.assertRaises(errors.EngineError) as caught):
            self.run_admission(lambda conn, _a, _d, ctx: self.record(conn, ctx))
        self.assertEqual(caught.exception.code, "E-ADMISSION-COMMIT")
        self.assertEqual(self.rows(), [(0, "chain-start"), (1, "void")])

    def test_admission_read_back_resolves_its_mark(self):
        execute = approvals._execute
        outcome = []
        def store_then_raise(conn, sql, args=()):
            execute(conn, sql, args)
            if sql == "COMMIT" and not outcome:
                outcome.append("stored")
                raise sqlite3.OperationalError("stored but raised")
        with (mock.patch.object(approvals, "_execute", side_effect=store_then_raise),
              mock.patch.object(approvals, "resolve_commit_raised",
                                wraps=approvals.resolve_commit_raised) as resolve):
            receipt = self.run_admission(lambda conn, _a, _d, ctx: self.record(conn, ctx))
        resolve.assert_called_once()
        self.assertEqual(approvals._marks[resolve.call_args.args[1].ordinal].outcome, "committed")
        self.assertEqual(self.conn.execute("SELECT id FROM relays").fetchone(), (receipt.relay_id,))

    def test_admission_after_running_void_returns_receipt(self):
        with (mock.patch.object(approval_seal, "committed", side_effect=ValueError("after COMMIT")),
              mock.patch.object(slips, "after_rollback", side_effect=AssertionError("must not run")) as recover):
            receipt = self.run_admission(lambda conn, _a, _d, ctx: self.record(conn, ctx))
        recover.assert_not_called()
        self.assertEqual(self.conn.execute("SELECT id FROM relays").fetchone(), (receipt.relay_id,))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM refusals").fetchone(), (0,))

    def test_admit_ends_its_turn(self):
        interruption = KeyboardInterrupt()
        def hook(conn, _a, _d, ctx):
            self.record(conn, ctx)
            raise interruption
        end = approvals.end_turn
        def checked_end(holder, outcome):
            self.assertNotIn(self.conn, submit._HOOK_FRAMES)
            self.assertFalse(self.conn.in_transaction)
            return end(holder, outcome)
        with (mock.patch.object(approvals, "end_turn", side_effect=checked_end) as ended,
              self.assertRaises(KeyboardInterrupt) as caught):
            self.run_admission(hook)
        self.assertIs(caught.exception, interruption)
        ended.assert_called_once()
        self.assertEqual(ended.call_args.args[1], "discarded")

    def test_end_turn_outcomes(self):
        from gc import collect
        from weakref import ref

        holder = submit.HookState(ledger_path=self.path)
        self.conn.execute("BEGIN IMMEDIATE").close()
        self.record(self.conn, replace(self.ctx, hook_state=holder))
        ordinal = holder.token.ordinal
        self.conn.rollback()
        weak = ref(holder)
        del holder
        collect()
        self.assertIsNone(weak())
        holder = submit.HookState(ledger_path=self.path)
        self.conn.execute("BEGIN IMMEDIATE").close()
        try:
            self.record(self.conn, replace(self.ctx, hook_state=holder))
            self.assertNotEqual(holder.token.ordinal, ordinal)
            self.assertEqual(len(approvals._current_turn(self.conn, holder).numbers), 1)
        finally:
            self.conn.rollback()
            approvals.end_turn(holder, "discarded")
        self.assertIsNone(approvals._current_turn(self.conn, holder))
        self.assertIsNone(approvals.end_turn(holder, "committed"))

    def test_commit_without_token_over_visible_reservation_refused(self):
        def hook(conn, _a, _d, ctx):
            self.record(conn, ctx)
        commit = approvals.commit
        def strip_token(conn, **kwargs):
            return commit(conn)
        with (mock.patch.object(approvals, "commit", side_effect=strip_token),
              mock.patch.object(approval_seal, "drain"),
              self.assertRaises(errors.EngineError) as caught):
            self.run_admission(hook)
        self.assertEqual(caught.exception.code, "E-ADMISSION-HOOK")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM relays").fetchone(), (0,))

    def test_local_path_gets_fresh_holder(self):
        seen = []
        def hook(conn, _a, _d, ctx):
            seen.append(ctx.hook_state)
        self.run_admission(hook)
        self.ctx = replace(self.ctx, submission_key=self.ctx.submission_key + "-second")
        self.run_admission(hook)
        self.assertIsNot(seen[0], seen[1])
        self.assertEqual([h.ledger_path for h in seen], [self.path, self.path])

    def test_local_reserve_then_record_fault_settles_promptly(self):
        target = approvals._write_event
        def refuse(conn, project, chain, number, kind, payload):
            if kind == "slip-revoked":
                raise ValueError("event write after reserve")
            return target(conn, project, chain, number, kind, payload)
        answers = []
        def recovery(conn, ctx):
            answer = slips.after_rollback(conn, ctx)
            answers.append(answer)
            return answer
        with (mock.patch.object(approvals, "_write_event", side_effect=refuse),
              mock.patch.object(approval_seal, "drain"),
              self.assertRaises(errors.EngineError) as caught):
            self.run_admission(lambda conn, _a, _d, ctx: self.record(conn, ctx), recovery)
        self.assertEqual(caught.exception.code, "E-ADMISSION-HOOK")
        self.assertEqual(answers, ["voided"])
        self.assertEqual(self.rows(), [(0, "chain-start"), (1, "void")])

    def test_deferred_notice_follows_its_transaction(self):
        older = self.seed()
        holder = submit.HookState(ledger_path=self.path)
        self.conn.execute("BEGIN IMMEDIATE").close()
        try:
            approvals.void_own_open(self.conn, self.project, occasion="running", custody=holder)
            turn = approvals._current_turn(self.conn, holder)
            self.assertEqual([n["transaction_ordinal"] for n in turn.notices], [older.transaction])
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM lifecycle_outbox").fetchone(), (0,))
        finally:
            self.conn.rollback()
            approvals.end_turn(holder, "discarded")
        self.assertFalse(turn.notices)
        self.conn.execute("BEGIN IMMEDIATE").close()
        try:
            approvals.void_own_open(self.conn, self.project, occasion="running")
            self.assertEqual(self.conn.execute(
                "SELECT transaction_ordinal FROM lifecycle_outbox").fetchall(),
                [(older.transaction,)])
        finally:
            self.conn.rollback()

    def test_path_h_prompt_void_reaches_other_number(self):
        self.check_local_recovery("H")

    def test_engine_void_drains_after_engine_commit(self):
        older = self.seed()
        def check(project, chain, *, through):
            self.assertFalse(self.conn.in_transaction)
            self.assertEqual((project, chain, through), (self.project, self.chain, older.number + 1))
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM lifecycle_outbox").fetchone(), (1,))
        with mock.patch.object(approval_seal, "drain", side_effect=check) as drain:
            self.run_admission(lambda conn, _a, _d, ctx: self.record(conn, ctx))
        drain.assert_called_once()

    def test_after_rollback_reads_token_from_hook_state(self):
        entry = self.seed()
        holder = submit.HookState(ledger_path=self.path, token=approvals.AttemptToken(
            self.project, self.chain, entry.transaction))
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("PRAGMA foreign_keys=ON").close()
            conn.execute("BEGIN IMMEDIATE").close()
            self.assertEqual(slips.after_rollback(conn, replace(self.ctx, hook_state=holder)), "voided")
            with mock.patch.object(approval_seal, "drain"):
                approvals.commit(conn)
        self.assertEqual(self.rows()[-1], (entry.number, "void"))

    def test_prompt_void_keeps_its_sweep(self):
        older = self.seed()
        self.conn.execute("BEGIN IMMEDIATE").close()
        try:
            number = approval_seal.reserve(
                self.project, self.chain, kind="slip-revoked", subject="attempt-fixture",
                payload=b'{"slip_id":"attempt-fixture"}', transaction=older.transaction + 10000,
                declared_kinds=("slip-revoked",))
            holder = submit.HookState(ledger_path=self.path, token=approvals.AttemptToken(
                self.project, self.chain, older.transaction + 10000))
            self.assertEqual(slips.after_rollback(self.conn, replace(self.ctx, hook_state=holder)), "voided")
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM lifecycle_outbox").fetchone(), (0,))
            with mock.patch.object(approval_seal, "drain"):
                approvals.commit(self.conn)
        finally:
            if self.conn.in_transaction:
                self.conn.rollback()
        self.assertEqual(self.rows()[-2:], [(older.number, "void"), (number, "void")])
        self.assertEqual(self.conn.execute(
            "SELECT transaction_ordinal FROM lifecycle_outbox").fetchall(), [(older.transaction,)])

    def test_commit_token_checked(self):
        holder = submit.HookState(ledger_path=self.path)
        self.conn.execute("BEGIN IMMEDIATE").close()
        try:
            self.record(self.conn, replace(self.ctx, hook_state=holder))
            for token in (replace(holder.token, ordinal=-1), replace(holder.token, project_id="other")):
                with self.assertRaises(approvals.CommitRefused):
                    approvals.commit(self.conn, transaction=token)
                self.assertTrue(self.conn.in_transaction)
            class OtherConnection:
                def __getattr__(proxy, key):
                    return getattr(self.conn, key)
            approvals.commit(OtherConnection(), transaction=holder.token)
        finally:
            if self.conn.in_transaction:
                self.conn.rollback()
            approvals.end_turn(holder, "discarded")
        self.assertEqual(approvals._marks[holder.token.ordinal].outcome, "committed")

    def test_local_read_back_respects_custody(self):
        execute = approvals._execute
        def store_then_raise(conn, sql, args=()):
            execute(conn, sql, args)
            if sql == "COMMIT":
                raise sqlite3.OperationalError("stored plain admission")
        with (mock.patch.object(approvals, "_execute", side_effect=store_then_raise),
              mock.patch.object(approvals, "resolve_commit_raised") as resolve):
            receipt = self.run_admission(lambda *_args: None)
        resolve.assert_not_called()
        self.assertEqual(self.conn.execute("SELECT id FROM relays").fetchone(), (receipt.relay_id,))


class RecordsTransferTests(writer_fixture.ProjectWriterFixture):
    project = writer_fixture.P

    def bind(self):
        records_seal._binding(self)
        self.path = store_layout.ledger_path(self.root, self.project)
        with closing(store_layout.open_ledger(self.root, self.project)) as conn:
            conn.execute("BEGIN IMMEDIATE").close()
            self.chain = approvals.mint_chain(conn, self.project, predecessor=None, job_id=None)
            conn.commit()
        fd = os.open(self.path, os.O_RDONLY)
        try:
            approval_seal.set_current(self.project, self.chain, ledger_fd=fd,
                                      expected=None, bind="first")
        finally:
            os.close(fd)

    def reserve(self, conn, holder=None):
        return approvals.record(conn, self.project, "slip-revoked",
                                {"slip_id": "transfer-fixture"}, custody=holder)

    def submit_transfer(self, writer, run):
        def opened(turn):
            turn.open_sender_writes()
            return run(turn)
        return writer.submit_transfer(api_writer.TransferJob(self.project, opened))

    def run_record(self, writer):
        path = writer.ledger_file(self.project)
        holder = submit.HookState(ledger_path=path)
        sender = submit.SeatRef("operator", "operator", "operator", None, self.project)
        ctx = submit.SubmitContext(sender, None, lambda: 1_700_000_000_000, None,
                                   "placeholder", hook_state=holder,
                                   after_admit_writes=frozenset({"authority_events"}))
        try:
            def run(turn):
                with submit._hook_frame(turn.sender, ctx, "record"):
                    self.reserve(turn.sender, holder)
                self.assertFalse(turn._refusals)
                return api_writer.JobOutcome(True, 7, records=holder.token)
            return self.submit_transfer(writer, run), holder.token
        finally:
            approvals.end_turn(holder, "discarded")

    def test_transfer_turn_commits_through_approvals_commit(self):
        self.bind()
        writer = self.writer()
        with (mock.patch.object(approvals, "commit", wraps=approvals.commit) as commit,
              mock.patch.object(approval_seal, "committed") as sealed):
            outcome, token = self.run_record(writer)
        self.assertTrue(outcome.commit, outcome)
        self.assertEqual(commit.call_args.kwargs["transaction"], token)
        sealed.assert_called_once_with(self.project, self.chain)
        self.assertEqual(approvals._marks[token.ordinal].outcome, "committed")

    def test_running_sweep_under_the_guard_uses_the_holder(self):
        self.bind()
        with closing(store_layout.open_ledger(self.root, self.project)) as conn:
            conn.execute("BEGIN IMMEDIATE").close()
            n = self.reserve(conn)
            older, = approval_seal.reservations_above(self.project, self.chain, n - 1)
            conn.rollback()
        writer = self.writer()
        with (mock.patch.object(lifecycle_outbox, "append_settlement_row",
                                wraps=lifecycle_outbox.append_settlement_row) as append,
              mock.patch.object(approvals, "_at_ms", return_value=VOID_CLOCK_MS),
              mock.patch.object(approval_seal, "drain") as drain):
            outcome, token = self.run_record(writer)
        self.assertTrue(outcome.commit, outcome)
        self.assertEqual(token.chain_id, self.chain)
        append.assert_called_once()
        self.assertEqual(append.call_args.kwargs["transaction_ordinal"], older.transaction)
        drain.assert_called_once_with(self.project, self.chain, through=n + 1)
        with closing(store_layout.open_ledger(self.root, self.project)) as conn:
            assert_committed_notice(self, conn, self.project, self.chain, older)

    def test_transfer_hook_records_with_no_trace(self):
        self.bind()
        writer = self.writer()
        outcome, token = self.run_record(writer)
        self.assertTrue(outcome.commit, outcome)
        self.assertIsInstance(token, approvals.AttemptToken)

    def test_commit_seam_keeps_one_argument_call(self):
        writer = self.writer()
        commit = api_writer._commit_sender
        def one_arg(conn):
            return commit(conn)
        with ExitStack() as stack:
            seam = stack.enter_context(mock.patch.object(api_writer, "_commit_sender", side_effect=one_arg))
            sealed = [stack.enter_context(mock.patch.object(
                approval_seal, name, side_effect=AssertionError(name)))
                for name in dir(approval_seal)
                if not name.startswith("_") and callable(getattr(approval_seal, name))]
            outcome = self.submit_transfer(writer, lambda _: api_writer.JobOutcome(True, 7))
        self.assertTrue(outcome.commit, outcome)
        seam.assert_called_once()
        self.assertEqual(seam.call_args.kwargs, {})
        for spy in sealed:
            spy.assert_not_called()
        with closing(store_layout.open_ledger(self.root, self.project)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM lifecycle_outbox").fetchone(), (0,))

    def test_transfer_commit_refusal_before_commit(self):
        self.bind()
        writer = self.writer()
        token = approvals.AttemptToken(self.project, self.chain, -1)
        def run(turn):
            turn.sender.execute("UPDATE projects SET name='must-not-commit'").close()
            return api_writer.JobOutcome(True, 7, records=token)
        outcome = self.submit_transfer(writer, run)
        self.assertFalse(outcome.commit)
        self.assertEqual(outcome.fault, "commit_failed")
        with closing(store_layout.open_ledger(self.root, self.project)) as conn:
            self.assertEqual(conn.execute("SELECT name FROM projects").fetchone(), ("before",))
