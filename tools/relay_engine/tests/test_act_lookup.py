"""The ledger probe works on real rows and decides independently of I/O."""
import sqlite3
import unittest

from relay_engine import act_lookup as lookup, schema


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
