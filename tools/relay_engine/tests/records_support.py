"""Test-only fixtures for recording on a real seal service."""

from contextlib import closing
import sqlite3

from relay_engine import approval_seal, approvals, lifecycle_outbox
from relay_engine.tests import records_seal
from relay_engine.tests.test_slips import SlipStore


class RecordsStore(SlipStore):
    def setUp(self):
        super().setUp()
        self.conn = records_seal.bind_real_seal(self, self.conn)


def crash(store):
    store.conn = records_seal.restart(store, store.conn)
    return store


class FakeCommit:
    """Raise the supplied SQLite code either before or after storing."""

    def __init__(self, conn, *, stores: bool, code: int):
        self.conn, self.stores, self.code = conn, stores, code

    @property
    def in_transaction(self):
        return self.conn.in_transaction

    def set_trace_callback(self, callback):
        return self.conn.set_trace_callback(callback)

    def execute(self, sql, parameters=()):
        if sql != "COMMIT":
            return self.conn.execute(sql, parameters)
        if self.stores:
            self.conn.execute(sql, parameters).close()
        error = sqlite3.OperationalError("fixture commit raised")
        error.sqlite_errorcode = self.code
        raise error


class StoreSteps:
    """Exercise Authority's part of Store's lifecycle through its public calls."""

    def __init__(self, store):
        self.store = store

    def start(self, project_id):
        conn = self.store.conn
        conn.execute("BEGIN IMMEDIATE").close()
        try:
            approvals.check_current(conn, project_id)
            chain_id = approval_seal.current_chain(project_id)
            settlement = approvals.settle_open(conn, project_id, chain_id)
            if settlement.outcome == "question":
                return settlement
            if settlement.entries:
                entries = settlement.entries
                lifecycle_outbox.append_settlement_row(
                    conn, project_id=project_id,
                    outcome="finished" if settlement.outcome == "rolled-forward" else "undone",
                    occasion="start", chain_id=chain_id,
                    runtime_instance_id=entries[0].runtime_instance_id,
                    transaction_ordinal=entries[0].transaction,
                    events=tuple(lifecycle_outbox.SettledEvent(
                        entry.number, entry.kind, entry.subject) for entry in entries),
                    committed_at_ms=approvals._at_ms(),
                )
            approvals.note_settlement(conn, project_id, chain_id)
            approvals.commit(conn)
            return settlement
        finally:
            if conn.in_transaction:
                conn.rollback()

    def graceful_stop(self):
        conn = self.store.conn
        with closing(conn.execute("SELECT id FROM projects ORDER BY id")) as cursor:
            projects = cursor.fetchall()
        for project_id, in projects:
            conn.execute("BEGIN IMMEDIATE").close()
            try:
                approvals.void_own_open(conn, project_id, occasion="stop")
                approvals.note_settlement(conn, project_id,
                                          approval_seal.current_chain(project_id))
                approvals.commit(conn)
            finally:
                if conn.in_transaction:
                    conn.rollback()

    def join(self, project_id):
        self.start(project_id)


class ActJobStandIn:
    """Run Authority's half of the Platform act turn in a fixture."""

    def __init__(self, store):
        self.store = store

    def act(self, seat_id, effect, now_ms):
        from relay_engine import authority, slips

        conn = self.store.conn
        turn = None
        conn.execute("BEGIN IMMEDIATE").close()
        try:
            answer = authority.act_entry(conn, seat_id, effect, now_ms)
            if answer.outcome == "held" and answer.code == "authority.check-unavailable":
                turn = approvals._current_turn(conn)
                if turn is None or not turn.numbers:
                    conn.rollback()
                    return answer
                raise approvals.RecordsFault("fixture.act-refused")
            turn = approvals._current_turn(conn)
            approvals.commit(conn)
            return answer
        except Exception:
            turn = turn if turn is not None else approvals._current_turn(conn)
            if conn.in_transaction:
                conn.rollback()
            if turn is None or not turn.numbers:
                raise
            conn.execute("BEGIN IMMEDIATE").close()
            try:
                result = approvals.void_own_open(conn, turn.project_id, occasion="prompt",
                                                 transaction=turn.ordinal)
                approvals.commit(conn)
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                return slips.Answer("held", "authority.check-unavailable",
                                    "the outcome is not yet known", "ask the operator",
                                    None, None)
            reason = ("the branch was not bound and a notice was raised"
                      if result == "already-voided" else "the branch was not bound")
            return slips.Answer("held", "authority.check-unavailable", reason,
                                "retry the act", None, None)


def put_back_in_place(path, copy):
    """Replace the fixture ledger's contents with an earlier fixture snapshot."""
    from pathlib import Path

    path, copy = Path(path), Path(copy)
    if path.parent.resolve() != copy.parent.resolve() or path.samefile(copy):
        raise ValueError("expected two distinct ledgers in the fixture directory")
    with path.open("r+b") as target, copy.open("rb") as snapshot:
        data = snapshot.read()
        target.write(data)
        target.truncate()
