"""The ledger probe works on real rows and decides independently of I/O."""
from contextlib import ExitStack, closing
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from relay_engine import act_lookup as lookup, api_writer, approvals, authority, schema, slips, store_layout, strings
from relay_engine.tests import records_seal, test_records_slips, test_submit
from relay_engine.tests.writer_support import serve_for_test


class NoHistoryCursor(sqlite3.Cursor):
    def execute(self, sql, parameters=()):
        normalized = ' '.join(sql.lower().split())
        if 'from seat_sessions' in normalized and 'ended_at is null' not in normalized:
            raise sqlite3.OperationalError('historical branch touched')
        return super().execute(sql, parameters)


class NoHistoryConnection(sqlite3.Connection):
    def cursor(self, factory=NoHistoryCursor):
        return super().cursor(factory)

    def execute(self, sql, parameters=()):
        return self.cursor().execute(sql, parameters)


class ProbeTests(unittest.TestCase):
    def ledger(self, project, *, without_host_index=False, factory=sqlite3.Connection):
        conn = sqlite3.connect(':memory:', isolation_level=None, factory=factory)
        self.addCleanup(conn.close)
        schema.init_v3(conn)
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('INSERT INTO projects (id,name,created_at) VALUES (?,?,1)', (project, project))
        conn.execute('INSERT INTO team_instances'
                     ' (id,project_id,name,level,opened_at,opened_by)'
                     " VALUES ('team',?,'team','pair',1,'operator')", (project,))
        if without_host_index:
            conn.execute('DROP INDEX seat_sessions_host_open')
        return conn

    def row(self, conn, seat='seat', *, state='occupied', ended=None):
        occupant = f'{seat}-occupant'
        conn.execute("INSERT INTO seats VALUES (?,'team',?,?)", (seat, seat, state))
        conn.execute('INSERT INTO seat_occupants VALUES (?,?,?,?,1,NULL)',
                     (occupant, seat, occupant, 'verifier'))
        conn.execute('INSERT INTO seat_sessions'
                     ' (id,seat_id,occupant_id,host,host_session_id,generation,'
                     ' signed_in_at,last_seen_at,ended_at)'
                     " VALUES (?,?,?,'codex','host-session',1,1,1,?)",
                     (f'{seat}-session', seat, occupant, ended))

    def read(self, conn, project):
        return lookup.read_ledger(conn, project, f'Project {project}', 'codex', 'host-session')

    def decide(self, *reads, unread=frozenset(), record=None):
        return lookup.decide(reads, unread, record)

    def test_probe_forms(self):
        a, b = self.ledger('A'), self.ledger('B')
        self.assertEqual(self.decide(self.read(a, 'A'), self.read(b, 'B')),
                         lookup.SeatFind('no-seat', None, None, None, None, None))
        self.row(a)
        self.assertEqual(self.decide(self.read(a, 'A'), self.read(b, 'B')),
                         lookup.SeatFind('seat', 'seat', 'team.seat', 'A', 'Project A', None))
        conn = self.ledger('C')
        self.row(conn, state='stood-down')
        read = self.read(conn, 'C')
        self.assertEqual(read.unbound, (lookup.UnboundHit('seat', 'team.seat', 'stood-down'),))
        self.assertEqual(self.decide(read),
                         lookup.SeatFind('not-current', None, None, None, None, 'stood-down'))
        self.row(b)
        self.assertEqual(self.decide(self.read(a, 'A'), self.read(b, 'B')).form, 'unanswerable')
        a.execute('UPDATE seat_sessions SET ended_at=2')
        self.assertEqual(self.decide(self.read(a, 'A')).cause, 'ended')
        fault = self.ledger('D', without_host_index=True)
        self.row(fault)
        self.row(fault, 'other', state='stood-down')
        self.assertEqual(self.decide(self.read(fault, 'D')).form, 'unanswerable')

    def test_lookup_rule(self):
        for kind, statement in (
            ('ended', 'UPDATE seat_sessions SET ended_at=2'),
            ('not-occupant', 'UPDATE seat_occupants SET ended_at=2'),
            ('stood-down', "UPDATE seats SET state='stood-down'"),
            ('team-closed', 'UPDATE team_instances SET closed_at=2'),
        ):
            with self.subTest(kind=kind):
                conn = self.ledger('A')
                self.row(conn)
                self.assertEqual(self.decide(self.read(conn, 'A')).form, 'seat')
                conn.execute(statement)
                result = self.decide(self.read(conn, 'A'))
                self.assertEqual((result.form, result.cause), ('not-current', kind))

    def test_lookup_rule_precedence(self):
        closed = self.ledger('A')
        self.row(closed, state='stood-down')
        closed.execute('UPDATE team_instances SET closed_at=2')
        self.assertEqual(self.decide(self.read(closed, 'A')).cause, 'stood-down')

        replaced = self.ledger('B')
        self.row(replaced, state='stood-down')
        replaced.execute('UPDATE seat_occupants SET ended_at=2')
        self.assertEqual(self.decide(self.read(replaced, 'B')).cause, 'not-occupant')

    def test_lookup_rule_vacant_is_not_stood_down(self):
        conn = self.ledger('A')
        self.row(conn, state='vacant')
        self.assertEqual(self.decide(self.read(conn, 'A')),
                         lookup.SeatFind('seat', 'seat', 'team.seat', 'A', 'Project A', None))

    def test_binding_current_reports_ended_row_directly(self):
        conn = self.ledger('A')
        self.row(conn, ended=2)
        cursor = conn.cursor()
        cursor.row_factory = sqlite3.Row
        row = cursor.execute('SELECT ended_at, occupant_id, seat_id FROM seat_sessions').fetchone()
        cursor.close()
        self.assertEqual(lookup.binding_current(conn, row), 'ended')

    def test_record_seat_mismatch_not_current(self):
        conn = self.ledger('A')
        self.row(conn)
        read = self.read(conn, 'A')
        self.assertEqual(self.decide(read, record='seat').seat_id, 'seat')
        self.assertEqual(self.decide(read, record='other'),
                         lookup.SeatFind('not-current', None, None, None, None, 'record-other-seat'))

    def test_probe_unread_rules(self):
        conn = self.ledger('A')
        self.row(conn)
        unread = frozenset({'B'})
        self.assertEqual(self.decide(self.read(conn, 'A'), unread=unread).form, 'seat')
        conn.execute("UPDATE seats SET state='stood-down'")
        self.assertEqual(self.decide(self.read(conn, 'A'), unread=unread).cause, 'stood-down')
        conn.execute('UPDATE seat_sessions SET ended_at=2')
        for record in (None, 'seat'):
            for missing in (unread, frozenset({'C', 'B'})):
                with self.subTest(record=record, missing=missing):
                    self.assertEqual(self.decide(self.read(conn, 'A'), unread=missing, record=record),
                                     lookup.SeatFind('not-current', None, None, 'B', None,
                                                     'project-unreadable'))
        self.assertEqual(self.decide(self.read(conn, 'A')).cause, 'ended')
        conn.execute('DELETE FROM seat_sessions')
        empty = self.read(conn, 'A')
        for record in (None, 'seat'):
            self.assertEqual(self.decide(empty, unread=unread, record=record),
                             lookup.ProbeRefused(unread))
        self.assertEqual(self.decide(empty, record='seat').cause, 'record-without-row')

    def test_open_rows_read_by_index(self):
        conn = self.ledger('A')
        self.row(conn)
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            self.read(conn, 'A')
        finally:
            conn.set_trace_callback(None)
        open_statement, = (sql for sql in statements if 'from seat_sessions' in sql.lower())
        plan = conn.execute('EXPLAIN QUERY PLAN ' + open_statement).fetchall()
        self.assertTrue(any('seat_sessions_host_open' in row[3] for row in plan), plan)

    def test_history_untouched_after_open_match(self):
        conn = self.ledger('A', factory=NoHistoryConnection)
        self.row(conn, 'previous', ended=2)
        self.row(conn)
        self.assertEqual(self.read(conn, 'A').binding, (lookup.SeatHit('seat', 'team.seat'),))
        self.assertFalse(self.read(conn, 'A').ended)
        conn.execute("UPDATE seats SET state='stood-down' WHERE id='seat'")
        rows = self.read(conn, 'A')
        self.assertEqual(rows.unbound, (lookup.UnboundHit('seat', 'team.seat', 'stood-down'),))
        self.assertFalse(rows.ended)
        history_only = self.ledger('B')
        self.row(history_only, ended=2)
        self.assertTrue(self.read(history_only, 'B').ended)


_PROJECT = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
_ALLOW = slips.Answer('allow', None, None, None, None, None)


class CheckoutTests(unittest.TestCase):
    def test_checkout_by_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            main, linked = root / 'main', root / 'linked'

            def git(cwd, *args):
                return subprocess.run(
                    ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false', *args],
                    cwd=cwd, check=True, capture_output=True, text=True,
                ).stdout.strip()

            main.mkdir()
            git(main, 'init', '-q')
            git(main, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                'commit', '-q', '--allow-empty', '-m', 'fixture')
            git(main, 'worktree', 'add', '--detach', str(linked))
            relative = git(main, 'rev-parse', '--git-common-dir')
            self.assertEqual(relative, '.git')
            common = main / relative
            linked_common = linked / git(linked, 'rev-parse', '--git-common-dir')
            copy = root / 'copy'
            copy.mkdir()
            (copy / 'adt-checkout-id').write_text('checkout\n', encoding='ascii')
            marker = common / 'adt-checkout-id'
            marker.write_text('checkout\n', encoding='ascii')
            with closing(store_layout.open_catalogue(root / 'store', kind='isolated')) as cat:
                stat = common.stat()
                cat.execute("INSERT INTO project_routes VALUES (?, 'project', 'active', 1, NULL)",
                            (_PROJECT,)).close()
                cat.execute("INSERT INTO checkout_routes VALUES ('checkout', ?, 'repo', ?, ?,"
                            ' ?, ?, 1, NULL, NULL, NULL)',
                            (_PROJECT, str(common), str(root), stat.st_dev, stat.st_ino)).close()
                cat.commit()
                expected = lookup.RouteMatch('checkout', _PROJECT, 'repo')
                self.assertEqual(lookup.match_checkout(cat, str(common)), expected)
                self.assertEqual(lookup.match_checkout(cat, str(linked_common)), expected)
                self.assertIsNone(lookup.match_checkout(cat, str(copy)))
                marker.write_text('different', encoding='utf-8')
                self.assertIsNone(lookup.match_checkout(cat, str(common)))
                marker.unlink()
                self.assertIsNone(lookup.match_checkout(cat, str(common)))
                marker.symlink_to(copy / 'adt-checkout-id')
                self.assertIsNone(lookup.match_checkout(cat, str(common)))
                marker.unlink()
                found = lookup.SeatFind('seat', 'seat', 'team.seat', _PROJECT, 'project', None)
                run = mock.Mock()
                answer = lookup.act_answer(found, lookup.match_checkout(cat, str(common)), False, run)
                self.assertEqual((answer.outcome, answer.code),
                                 ('deny', 'authority.checkout-unregistered'))
                self.assertEqual(answer.unblocker, 'operator')
                run.assert_not_called()
                cat.execute("UPDATE checkout_routes SET ended_at=2, end_reason='matched'").close()
                marker.write_text('checkout', encoding='utf-8')
                self.assertIsNone(lookup.match_checkout(cat, str(common)))
                marker.unlink()
                cat.execute('UPDATE checkout_routes SET ended_at=NULL, end_reason=NULL').close()
                self.assertIsNone(lookup.match_checkout(cat, str(common)))

    def test_cross_project_from_ids(self):
        find = lookup.SeatFind('seat', 'seat', 'team.seat', _PROJECT, 'same name', None)
        route = lookup.RouteMatch('different-path', 'different-project', 'missing-repo')
        run = mock.Mock()
        result = lookup.act_answer(find, route, True, run)
        self.assertEqual((result.outcome, result.code), ('deny', 'authority.cross-project-commit'))
        self.assertEqual(result.unblocker, 'operator')
        run.assert_not_called()

    def test_stopped_before_ledger_read(self):
        find = lookup.SeatFind('seat', 'seat', 'team.seat', _PROJECT, 'project', None)
        route = lookup.RouteMatch('checkout', _PROJECT, 'missing-repo')
        run = mock.Mock()
        self.assertEqual(lookup.act_answer(find, route, True, run), slips.project_stopped_answer())
        self.assertEqual(lookup.act_answer(find, None, True, run).code,
                         'authority.checkout-unregistered')
        run.assert_not_called()
        run.return_value = _ALLOW
        self.assertIs(lookup.act_answer(find, route, False, run), _ALLOW)
        run.assert_called_once_with()


class JobTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'store'
        store_layout.open_catalogue(self.root, kind='isolated').close()
        self.ledger_path = store_layout.ledger_path(self.root, _PROJECT)
        with closing(store_layout.open_ledger(self.root, _PROJECT, create=True)) as conn:
            conn.execute("INSERT INTO projects (id,name,created_at) VALUES (?, 'project', 1)", (_PROJECT,)).close()
            conn.execute("INSERT INTO repositories VALUES ('repo', ?, 'repo')", (_PROJECT,)).close()
            conn.execute("INSERT INTO team_instances (id,project_id,name,level,opened_at,opened_by)"
                         " VALUES ('team',?,'team','pair',1,'operator')", (_PROJECT,)).close()
            conn.execute("INSERT INTO seats VALUES ('seat','team','implementer','occupied')").close()
            conn.execute("INSERT INTO seat_occupants VALUES ('old','seat','key','v',1,NULL)").close()
            conn.execute("INSERT INTO seat_sessions (id,seat_id,occupant_id,host,host_session_id,"
                         "generation,signed_in_at,last_seen_at,ended_at)"
                         " VALUES ('session','seat','old','codex','host-session',1,1,1,NULL)").close()
            conn.commit()
        self.phases = []
        self.writer = api_writer.StoreWriter(self.root, runtime_instance_id='r1',
                                             phase_hook=self.phases.append)
        self.writer.start()
        self.addCleanup(self.writer.close)
        serve_for_test(self.writer, _PROJECT)

    def job(self, *, clock=lambda: 1, repository='repo'):
        found = lookup.SeatFind('seat', 'seat', 'team.implementer', _PROJECT, 'project', None)
        return lookup.ActJob(frozenset({self.writer.ledger_file(_PROJECT)}), found,
                             lookup.RouteMatch('checkout', _PROJECT, repository),
                             slips.Effect('commit', repository, 'work'), 'codex',
                             'host-session', 2, clock, 1)

    def run_job(self, job, trace, wrap=lambda c: c, observed=None):
        def run(conn):
            conn.set_trace_callback(trace.append)
            try:
                result = job.run(wrap(conn))
                if observed is not None:
                    observed.append(result)
                return result
            finally:
                conn.set_trace_callback(None)

        return self.writer.submit_callee(_PROJECT, SimpleNamespace(run=run, files=job.files))

    def binding_rows(self):
        with closing(sqlite3.connect(self.ledger_path)) as conn:
            return conn.execute('SELECT * FROM branch_bindings').fetchall()

    def test_route_repository_checked_last(self):
        job = self.job(repository='missing')
        with mock.patch.object(authority, 'act_entry') as act:
            outcome = self.run_job(job, [])
        self.assertEqual((outcome.value.outcome, outcome.value.code),
                         ('deny', 'authority.checkout-unregistered'))
        self.assertEqual(outcome.value.unblocker, 'operator')
        act.assert_not_called()

    def test_late_job_dropped_at_dequeue(self):
        trace = []
        outcome = self.run_job(self.job(clock=lambda: 3), trace)
        self.assertFalse(outcome.commit)
        self.assertEqual(outcome.value.code, 'seat-found-unavailable')
        self.assertEqual(trace, [])
        self.assertEqual(self.binding_rows(), [])

    def test_late_job_rolled_back_before_commit(self):
        trace = []
        clock = iter((1, 3))
        with mock.patch.object(authority, 'act_entry', return_value=_ALLOW):
            outcome = self.run_job(self.job(clock=lambda: next(clock)), trace)
        self.assertFalse(outcome.commit)
        self.assertEqual(outcome.value.code, 'seat-found-unavailable')
        self.assertEqual(self.transactions(trace), ['BEGIN IMMEDIATE', 'ROLLBACK'])
        self.assertEqual(self.binding_rows(), [])

    def test_act_job_rolls_back_on_interrupt(self):
        interrupt = KeyboardInterrupt('fixture interrupt')
        trace = []
        with mock.patch.object(authority, 'act_entry', side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt) as caught:
                self.run_job(self.job(), trace)
        self.assertIs(caught.exception, interrupt)
        self.assertEqual(self.transactions(trace), ['BEGIN IMMEDIATE', 'ROLLBACK'])
        self.assertEqual(self.binding_rows(), [])

    def test_act_job_preserves_interrupt_when_callee_rollback_raises(self):
        interrupt = KeyboardInterrupt('fixture interrupt')
        cleanup = sqlite3.OperationalError('fixture callee rollback failure')
        trace = []

        class RefuseCalleeRollback:
            def __init__(self, conn):
                self.conn = conn

            def __getattr__(self, name):
                return getattr(self.conn, name)

            def rollback(self):
                raise cleanup

        with mock.patch.object(authority, 'act_entry', side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt) as caught:
                self.run_job(self.job(), trace, wrap=RefuseCalleeRollback)
        self.assertIs(caught.exception, interrupt)
        self.assertEqual(self.binding_rows(), [])

    def test_act_job_stale_binding_held_at_handed(self):
        cases = (
            ('rebound', "UPDATE seat_sessions SET ended_at=2 WHERE id='session';"
             " INSERT INTO seats VALUES ('other','team','planner','occupied');"
             " INSERT INTO seat_occupants VALUES ('next','other','next-key','v',2,NULL);"
             " INSERT INTO seat_sessions (id,seat_id,occupant_id,host,host_session_id,"
             " generation,signed_in_at,last_seen_at,ended_at)"
             " VALUES ('new-session','other','next','codex','host-session',2,2,2,NULL);",
             "DELETE FROM seat_sessions WHERE id='new-session';"
             " DELETE FROM seat_occupants WHERE id='next'; DELETE FROM seats WHERE id='other';"
             " UPDATE seat_sessions SET ended_at=NULL WHERE id='session';"),
            ('not-occupant', "UPDATE seat_occupants SET ended_at=2 WHERE id='old'",
             "UPDATE seat_occupants SET ended_at=NULL WHERE id='old'"),
            ('ended', 'UPDATE seat_sessions SET ended_at=2',
             'UPDATE seat_sessions SET ended_at=NULL'),
            ('stood-down', "UPDATE seats SET state='stood-down'",
             "UPDATE seats SET state='occupied'"),
            ('team-closed', 'UPDATE team_instances SET closed_at=2',
             'UPDATE team_instances SET closed_at=NULL'),
        )
        for cause, change, reset in cases:
            with self.subTest(cause=cause):
                trace = []
                self.phases.clear()
                outer = self

                class AtBegin:
                    def __init__(self, conn):
                        self.conn = conn

                    def __getattr__(self, name):
                        return getattr(self.conn, name)

                    def execute(self, sql, parameters=()):
                        if sql == 'BEGIN IMMEDIATE':
                            outer.assertIn('handed', outer.phases)
                            with closing(sqlite3.connect(outer.ledger_path, isolation_level=None)) as other:
                                other.executescript(change).close()
                        return self.conn.execute(sql, parameters)

                try:
                    with mock.patch.object(authority, 'act_entry', return_value=_ALLOW) as act:
                        result = self.run_job(self.job(), trace, wrap=AtBegin)
                    self.assertFalse(result.commit)
                    self.assertEqual(result.value.code, 'authority.session-not-current')
                    act.assert_not_called()
                    expected_cause = 'ended' if cause == 'rebound' else cause
                    reason, _ = slips.session_not_current_words(expected_cause, None)
                    self.assertEqual(result.value.reason, reason)
                    self.assertEqual(result.value.unblocker, 'operator')
                    self.assertEqual(self.transactions(trace), ['BEGIN IMMEDIATE', 'ROLLBACK'])
                    self.assertEqual(self.binding_rows(), [])
                finally:
                    with closing(sqlite3.connect(self.ledger_path, isolation_level=None)) as conn:
                        conn.executescript(reset).close()
        trace = []
        with mock.patch.object(authority, 'act_entry', return_value=_ALLOW) as act:
            self.assertEqual(self.run_job(self.job(), trace).value, _ALLOW)
        self.assertEqual(self.transactions(trace), ['BEGIN IMMEDIATE', 'COMMIT'])
        act.assert_called_once()

    @staticmethod
    def transactions(trace):
        return [sql for sql in trace if sql.startswith(('BEGIN', 'COMMIT', 'ROLLBACK'))]


    def test_callee_left_open_is_the_writers_refusal(self):
        def run(conn):
            conn.execute('BEGIN IMMEDIATE').close()
            return api_writer.JobOutcome(False, None)
        files = frozenset({self.writer.ledger_file(_PROJECT)})
        with self.assertRaises(api_writer.CalleeLeftTransaction):
            self.writer.submit_callee(_PROJECT, SimpleNamespace(run=run, files=files))
        self.assertEqual(self.binding_rows(), [])


class _ObservedActConnection(sqlite3.Connection):
    witness = None
    refuse_prompt_begin = False

    def set_trace_callback(self, callback):
        def both(sql):
            self.witness(sql)
            if callback is not None:
                callback(sql)

        super().set_trace_callback(both if self.witness is not None else callback)

    def execute(self, sql, parameters=()):
        if sql == 'BEGIN IMMEDIATE' and self.refuse_prompt_begin:
            if self.began:
                raise sqlite3.OperationalError('fixture prompt BEGIN refused')
            self.began = True
        return super().execute(sql, parameters)


class ActRecordsTests(unittest.TestCase):
    def fixture(self, scope):
        case = test_records_slips.RecordsSlipTests('test_slip_issued_records_supersession')
        scope.callback(case.doCleanups)
        temp = scope.enter_context(tempfile.TemporaryDirectory())
        root = Path(temp) / 'store'
        store_layout.open_catalogue(root, kind='isolated').close()
        ledger = store_layout.ledger_path(root, _PROJECT)
        runtime = store_layout.open_ledger(root, _PROJECT, create=True)
        case.addCleanup(runtime.close)

        def bind(owner, conn):
            if conn is not runtime:
                conn.backup(runtime)
                conn.close()
            return records_seal.bind_existing_ledger(owner, runtime)

        with mock.patch.object(records_seal, 'bind_real_seal', side_effect=bind):
            case.setUp()
        _, _, issued = case.build(design=False)
        with closing(case.conn.execute('SELECT bundle_id FROM slips WHERE id=?',
                                        (case.issued(issued),))) as cursor:
            bundle, = cursor.fetchone()
        # The shared admission fixture builds a foreign project for its own
        # tests. The real writer only opens a one-project ledger.
        foreign = (test_submit.PROJECT_Q,)
        case.conn.execute('DELETE FROM seat_occupants WHERE seat_id IN ('
                          'SELECT s.id FROM seats s JOIN team_instances t'
                          ' ON t.id=s.team_instance_id WHERE t.project_id=?)', foreign).close()
        case.conn.execute('DELETE FROM seats WHERE team_instance_id IN ('
                          'SELECT id FROM team_instances WHERE project_id=?)', foreign).close()
        # The foreign fixture has only its initial chain event. Prune it
        # before opening the writer, restoring the exact schema first.
        with closing(case.conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='authority_events_kept'"
        )) as cursor:
            restore_guard, = cursor.fetchone()
        case.conn.execute('DROP TRIGGER authority_events_kept').close()
        case.conn.execute('DELETE FROM authority_events WHERE project_id=?', foreign).close()
        case.conn.execute(restore_guard).close()
        for table in ('team_instances', 'repositories', 'approval_chains'):
            case.conn.execute(f'DELETE FROM {table} WHERE project_id=?', foreign).close()
        case.conn.execute('DELETE FROM projects WHERE id=?', foreign).close()
        with closing(case.conn.execute('PRAGMA foreign_key_check')) as cursor:
            self.assertEqual(cursor.fetchall(), [])
        seat = test_submit.IMPL.seat_id
        case.conn.execute("INSERT INTO seat_sessions (id,seat_id,occupant_id,host,host_session_id,"
                          " generation,signed_in_at,last_seen_at)"
                          " VALUES ('session',?,?,'codex','host-session',1,1,1)",
                          (seat, 'o-' + seat)).close()
        case.conn.commit()
        writer = api_writer.StoreWriter(root, runtime_instance_id='act-test')
        writer.start()
        scope.callback(writer.close)
        connect = sqlite3.connect
        ledger_uri = ledger.absolute().as_uri() + '?mode=rw'

        def observe(name, *args, **kwargs):
            if name == ledger_uri:
                kwargs['factory'] = _ObservedActConnection
            return connect(name, *args, **kwargs)

        with mock.patch.object(sqlite3, 'connect', side_effect=observe):
            serve_for_test(writer, _PROJECT)
        return case, writer, ledger, bundle

    def record_job(self, case, writer, clock):
        seat = test_submit.IMPL
        found = lookup.SeatFind('seat', seat.seat_id, seat.address, _PROJECT, 'project', None)
        return lookup.ActJob(frozenset({writer.ledger_file(_PROJECT)}), found,
                             lookup.RouteMatch('checkout', _PROJECT, 'repo-1'),
                             slips.Effect('commit', 'repo-1', 'work'), 'codex',
                             'host-session', 2, clock, case.clock)

    def submit(self, writer, job, trace, *, refuse_prompt_begin=False):
        def run(conn):
            conn.witness = trace.append
            conn.refuse_prompt_begin = refuse_prompt_begin
            conn.began = False
            conn.set_trace_callback(None)
            try:
                return job.run(conn)
            finally:
                conn.witness = None
                conn.refuse_prompt_begin = False
                conn.set_trace_callback(None)
        return writer.submit_callee(_PROJECT, SimpleNamespace(files=job.files, run=run))

    def readback(self, ledger, since):
        with closing(sqlite3.connect(ledger)) as conn:
            bindings = conn.execute('SELECT repository_id, branch, seat_id, bundle_id'
                                    ' FROM branch_bindings').fetchall()
            events = conn.execute('SELECT number, kind FROM authority_events'
                                  ' WHERE project_id=? AND number>? ORDER BY number',
                                  (_PROJECT, since)).fetchall()
            return bindings, events

    def test_act_job_one_transaction_through_writer(self):
        with ExitStack() as scope:
            case, writer, ledger, bundle = self.fixture(scope)
            since = case.events()[-1].number
            trace = []
            job = self.record_job(case, writer, lambda: 1)
            with mock.patch.object(approvals, 'commit', wraps=approvals.commit) as commit:
                outcome = self.submit(writer, job, trace)
            self.assertTrue(outcome.commit)
            self.assertEqual(outcome.value.outcome, 'allow')
            commit.assert_called_once()
            self.assertEqual(JobTests.transactions(trace), ['BEGIN IMMEDIATE', 'COMMIT'])
            self.assertEqual(self.readback(ledger, since), (
                [('repo-1', 'work', test_submit.IMPL.seat_id, bundle)],
                [(since + 1, 'branch-bound')],
            ))

    def test_act_job_prompt_void_answers(self):
        for mode in ('expired', 'already-voided', 'void-error', 'interrupt', 'published-error',
                     'void-commit-error', 'void-begin-error', 'commit-refused', 'held-reserved'):
            with self.subTest(mode=mode), ExitStack() as scope:
                case, writer, ledger, bundle = self.fixture(scope)
                since = case.events()[-1].number
                clock_states = iter((1, 3 if mode in ('expired', 'already-voided', 'void-error',
                                                     'void-commit-error', 'void-begin-error') else 1))
                job = self.record_job(case, writer, lambda: next(clock_states))
                act, commit, void = authority.act_entry, approvals.commit, approvals.void_own_open
                trace = []
                commits = []
                interrupt = KeyboardInterrupt('after reserving')

                def after_act(*args):
                    value = act(*args)
                    self.assertEqual(value.outcome, 'allow')
                    self.assertIsNotNone(approvals.reserved_attempt(args[0]))
                    if mode == 'interrupt':
                        raise interrupt
                    if mode == 'held-reserved':
                        return slips.Answer('held', 'authority.check-unavailable',
                                            strings.render('authority-fault'), 'operator', None, None)
                    return value

                def after_void(*args, **kwargs):
                    if kwargs['occasion'] != 'prompt':
                        return void(*args, **kwargs)
                    if mode == 'void-error':
                        raise sqlite3.OperationalError('void fixture error')
                    value = void(*args, **kwargs)
                    return 'already-voided' if mode == 'already-voided' else value

                def checked_commit(conn):
                    commits.append(None)
                    if mode == 'commit-refused' and len(commits) == 1:
                        raise approvals.CommitRefused('fixture')
                    if mode == 'void-commit-error':
                        raise sqlite3.OperationalError('void commit fixture error')
                    commit(conn)
                    if mode == 'published-error' and len(commits) == 1:
                        raise sqlite3.OperationalError('raised after publication')

                scope.enter_context(mock.patch.object(authority, 'act_entry', side_effect=after_act))
                scope.enter_context(mock.patch.object(approvals, 'void_own_open', side_effect=after_void))
                scope.enter_context(mock.patch.object(approvals, 'commit', side_effect=checked_commit))
                if mode == 'void-begin-error':
                    outcome = self.submit(writer, job, trace, refuse_prompt_begin=True)
                elif mode == 'interrupt':
                    with self.assertRaises(KeyboardInterrupt) as caught:
                        self.submit(writer, job, trace)
                    self.assertIs(caught.exception, interrupt)
                    self.assertEqual(self.readback(ledger, since), ([], []))
                    self.assertEqual(JobTests.transactions(trace), ['BEGIN IMMEDIATE', 'ROLLBACK'])
                    continue
                else:
                    outcome = self.submit(writer, job, trace)
                self.assertFalse(outcome.commit)
                self.assertEqual((outcome.value.outcome, outcome.value.code),
                                 ('held', 'authority.check-unavailable'))
                definite = mode in ('expired', 'already-voided', 'commit-refused', 'held-reserved')
                key = ('authority-act-not-bound-notice' if mode == 'already-voided'
                       else 'authority-act-not-bound' if definite else 'authority-act-outcome-unknown')
                self.assertEqual(outcome.value.reason, strings.render(key))
                self.assertEqual(outcome.value.unblocker, 'operator')
                rows, events = self.readback(ledger, since)
                if mode == 'published-error':
                    self.assertEqual(rows, [('repo-1', 'work', test_submit.IMPL.seat_id, bundle)])
                    self.assertEqual(events, [(since + 1, 'branch-bound')])
                elif definite:
                    self.assertEqual(rows, [])
                    self.assertEqual(events, [(since + 1, 'void')])
                    self.assertEqual(JobTests.transactions(trace),
                                     ['BEGIN IMMEDIATE', 'ROLLBACK', 'BEGIN IMMEDIATE', 'COMMIT'])
                    if mode == 'expired':
                        with closing(sqlite3.connect(ledger)) as conn:
                            self.assertIsNone(conn.execute(
                                "SELECT 1 FROM lifecycle_outbox WHERE subkind='settlement_undone'"
                            ).fetchone())
                else:
                    self.assertEqual((rows, events), ([], []))
