"""Record and refuse Authority writes on real migrated ledgers."""

from contextlib import closing, contextmanager
from dataclasses import replace
import io
import os
from threading import Event
import time
from types import SimpleNamespace
import unittest
from uuid import uuid4

from relay_engine import adt_cli, api_authority, api_service, api_sessions
from relay_engine import approval_seal, approvals, authority
from relay_engine import claims, header, merges, slips, store_cli, store_layout, submit
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.api_writer import JobOutcome, StoreWriter
from relay_engine.tests import records_seal
from relay_engine.tests.test_slips import with_repo
from relay_engine.tests import test_store_migrate
from relay_engine.tests.test_submit import GIT_STATE, IMPL, ORCH, PLANNER, draft

REPO, BRANCH, HEAD, TARGET = 'repo-1', 'work', 'a' * 40, 'main'
REVIEWER = submit.SeatRef('migrated-reviewer', 'v3.orchestrator-reviewer',
                          'orchestrator-reviewer', ORCH.team_instance_id, ORCH.project_id)
AUTHORITY_ROWS = ('authority_events', 'merge_claims', 'verification_requests', 'merge_requests',
                  'merge_intents', 'slips', 'slip_events', 'branch_bindings', 'apply_outcomes',
                  'relays', 'recipients', 'bodies', 'bundles')


class Directory:
    def __init__(self, project):
        self.seats = {seat.address: replace(seat, project_id=project)
                      for seat in (PLANNER, IMPL, ORCH, REVIEWER)}

    def resolve(self, address, sender):
        seat = self.seats.get(address)
        if seat is None or seat.project_id != sender.project_id:
            raise header.AddressRefused('unknown test seat')
        return seat

    def has_repository(self, name):
        return name in (REPO, 'bivpak')

    def checkout(self, repository):
        return None


def rows(conn, sql, *args):
    with closing(conn.execute(sql, args)) as cursor:
        return cursor.fetchall()


def snapshot(conn):
    return {table: rows(conn, f'SELECT * FROM {table} ORDER BY rowid')
            for table in AUTHORITY_ROWS}


class MigratedRecords(unittest.TestCase):
    def setUp(self):
        fixtures = test_store_migrate.StoreMigrationCopyTests()
        self.addCleanup(fixtures.doCleanups)
        fixtures.setUp()
        records_seal.retire(fixtures)
        _, self.root, turns, _, job = fixtures._cutover_fixture('authority-records')
        state = fixtures.checkpoint(self.root, job)[1]
        self.project = state['project_id']
        self.chain = state['first_chain']
        self.ledger = store_layout.ledger_path(self.root, self.project)
        self.directory = Directory(self.project)
        self.seal = self.root.parent / 'seal'
        (self.root / 'api-service.lock').touch(mode=0o600, exist_ok=True)
        output = io.StringIO()

        def require(purpose, fields, **_):
            self.assertEqual(purpose, 'migrate_continue')
            self.assertEqual(fields, {'store_root': str(self.root), 'job': job,
                                      'seal_root': str(self.seal)})
            return OperatorPrincipal('terminal')

        group = store_cli.store_group(None, require=require, stdin=io.StringIO('yes\n'), stdout=output)
        code = adt_cli.main(['store', 'migrate', 'continue', job, '--store-root', str(self.root),
                             '--seal-root', str(self.seal)], groups=(group,))
        self.assertEqual(code, 0, output.getvalue())
        self.assertEqual(fixtures._cutover_route(turns, self.project), 'active')

        self.now = time.time_ns() // 1_000_000
        self.seal_reports = []
        service = self.enterContext(approval_seal.install_for_root(
            self.seal, clock_ms=lambda: self.now, report=self.seal_reports.append))
        with closing(store_layout.open_ledger(self.root, self.project)) as conn:
            self.assertEqual(approval_seal.current_chain(self.project), self.chain)
            self.assertEqual(rows(conn, 'SELECT project_id, chain_id, predecessor_chain_id'
                                       ' FROM approval_chains'), [(self.project, self.chain, None)])
            self.assertEqual(rows(conn, 'SELECT chain_id, number, kind FROM authority_events'),
                             [(self.chain, 0, 'chain-start')])
            self.seed_identities(conn)

        stop = Event()
        self.renderer = api_service._ServiceSealRenderer(
            service, store_root=self.root, open_reader=store_layout.open_ledger_readonly,
            events_after=approvals.events_after, clock_ms=lambda: self.now,
            tick=lambda seconds: not stop.wait(seconds), wait=Event.wait, bound_s=5,
        )
        service.attach_renderer(self.renderer)
        self.addCleanup(self.stop_renderer, stop)
        self.renderer.start()

    def stop_renderer(self, stop):
        stop.set()
        self.assertTrue(self.renderer.stop())

    def seed_identities(self, conn):
        for team, name, level, parent in (
            (ORCH.team_instance_id, 'v3', 'orchestrator', None),
            (PLANNER.team_instance_id, 'v3-engine', 'pair', ORCH.team_instance_id),
        ):
            conn.execute(
                'INSERT INTO team_instances (id, project_id, name, level, opened_at, opened_by,'
                " parent_instance_id) VALUES (?, ?, ?, ?, ?, 'operator', ?)",
                (team, self.project, name, level, self.now, parent)).close()
        self.bindings = {}
        for seat in self.directory.seats.values():
            conn.execute('INSERT INTO seats (id, team_instance_id, role, state)'
                         " VALUES (?, ?, ?, 'occupied')",
                         (seat.seat_id, seat.team_instance_id, seat.role)).close()
            occupant = str(uuid4())
            conn.execute('INSERT INTO seat_occupants (id, seat_id, key_id, key_verifier, issued_at)'
                         " VALUES (?, ?, ?, 'fixture', ?)",
                         (occupant, seat.seat_id, str(uuid4()), self.now)).close()
            if seat.seat_id in (PLANNER.seat_id, ORCH.seat_id):
                session = str(uuid4())
                conn.execute('INSERT INTO seat_sessions (id, seat_id, occupant_id, host,'
                             ' host_session_id, generation, signed_in_at, last_seen_at)'
                             " VALUES (?, ?, ?, 'other', ?, 1, ?, ?)",
                             (session, seat.seat_id, occupant, str(uuid4()), self.now, self.now)).close()
                self.bindings[seat.seat_id] = api_sessions.current_binding(conn, session)
        conn.execute("INSERT INTO repositories VALUES (?, ?, 'bivpak')", (REPO, self.project)).close()
        conn.commit()

    @contextmanager
    def serving(self):
        writer = StoreWriter(self.root, runtime_instance_id=str(uuid4()))
        with closing(writer):
            writer.start()
            writer.open_project(self.project)
            # Start the renderer reader only after StoreWriter opens the ledger.
            self.renderer.ledger_opened(self.project)
            try:
                self.renderer.ledger_serving(self.project)
                with closing(store_layout.open_ledger(self.root, self.project)) as conn:
                    yield writer, conn
            finally:
                self.assertTrue(self.renderer.ledger_closing(self.project))

    def context(self, seat):
        return submit.SubmitContext(
            self.directory.seats[seat.address], GIT_STATE, lambda: self.now, self.directory,
            str(uuid4()), sender_check=lambda conn: conn.execute('SELECT 1').close(),
            after_admit=slips.on_admitted, after_admit_writes=slips.AFTER_ADMIT_WRITES,
            after_admit_reads_denied=slips.AFTER_ADMIT_READS_DENIED, after_rollback=slips.after_rollback,
        )

    def send(self, conn, seat, message):
        return submit.submit(conn, self.context(seat), message).relay_id

    @contextmanager
    def one_record(self, conn, kind):
        before = approvals.events_after(conn, self.project, self.chain, -1)
        added = []
        yield added
        after = approvals.events_after(conn, self.project, self.chain, -1)
        self.assertEqual(after[:-1], before)
        self.assertEqual(len(after), len(before) + 1)
        self.assertEqual((after[-1].number, after[-1].kind), (before[-1].number + 1, kind))
        added.append(after[-1])

    def issue_and_bind(self, conn):
        plan = self.root.parent / 'plan.md'
        plan.write_text('migrated authority fixture\n')
        refs = ('file:' + str(plan),)
        start = self.send(conn, PLANNER, draft(to=ORCH.address, bundle='migrated-authority'))
        deleg = self.send(conn, ORCH, draft(kind='PLAN', to=PLANNER.address, cc=IMPL.address,
                                           needs='act', parent=start))
        ask = self.send(conn, PLANNER, draft(kind='PLAN', to=IMPL.address, needs='review',
                                             parent=deleg, refs=refs))
        approved = self.send(conn, IMPL, draft(kind='PLAN-REVIEW', to=PLANNER.address,
                                               parent=ask, verdict='approve', refs=refs))
        [(request,)] = rows(conn, 'SELECT request_relay_id FROM verification_requests'
                                 ' WHERE claim_relay_id=?', approved)
        self.send(conn, REVIEWER, draft(kind='REVIEW', to=PLANNER.address, parent=request,
                                        verdict='approve'))
        self.assertEqual(claims.verification_state(conn, approved), 'approved')
        [(bundle,)] = rows(conn, 'SELECT bundle_id FROM relays WHERE id=?', approved)
        with self.one_record(conn, 'slip-issued') as issued:
            grant = self.send(conn, PLANNER, with_repo(draft(kind='IMPL', to=IMPL.address,
                                                             parent=approved, needs='act')))
        [(slip_id,)] = rows(conn, 'SELECT id FROM slips WHERE issued_in=? AND kind=? AND state=?'
                                ' AND bundle_id=? AND repository_id=? AND seat_id=?',
                            grant, 'implement', 'live', bundle, REPO, IMPL.seat_id)
        self.assertEqual(issued[0].payload['slip_id'], slip_id)
        self.assertEqual(issued[0].payload['issued_in'], grant)
        self.assertEqual(rows(conn, 'SELECT revision, event FROM slip_events WHERE slip_id=?', slip_id),
                         [(1, 'issue')])
        with self.one_record(conn, 'branch-bound') as bound:
            conn.execute('BEGIN IMMEDIATE').close()
            try:
                answer = authority.act_entry(conn, IMPL.seat_id, slips.Effect('commit', REPO, BRANCH),
                                             self.now)
                self.assertEqual((answer.outcome, answer.slip_id), ('allow', slip_id), answer)
                approvals.commit(conn)
            finally:
                if conn.in_transaction:
                    conn.rollback()
        self.assertEqual(rows(conn, 'SELECT seat_id, bundle_id FROM branch_bindings'
                                   ' WHERE repository_id=? AND branch=?', REPO, BRANCH),
                         [(IMPL.seat_id, bundle)])
        self.assertEqual(bound[0].payload, {'repository_id': REPO, 'branch': BRANCH,
                                           'seat_id': IMPL.seat_id, 'bundle_id': bundle,
                                           'slip_id': slip_id})
        return bundle

    def pr_turn(self, writer, operation, seat, args):
        # Use the Authority route's plain writer job and its custody lifetime.
        custody = submit.HookState(ledger_path=writer.ledger_file(self.project))
        outcome = None
        try:
            outcome = writer.submit(self.project, api_authority._PrJob(
                operation, args, self.bindings[seat.seat_id], lambda: self.now, custody))
        finally:
            approvals.end_turn(custody, 'committed' if outcome and outcome.commit else 'discarded')
        self.assertTrue(outcome.commit, outcome)
        self.assertIsNone(outcome.fault)
        return outcome.value

    def claim(self, writer, pr):
        step = self.pr_turn(writer, api_authority.PR_CLAIM, PLANNER, {
            'repository_id': REPO, 'pr': pr, 'head': HEAD,
            'head_branch': BRANCH, 'target_branch': TARGET,
        })
        self.assertEqual(step.outcome, 'claimed')
        return step.claim_id

    def request_merge(self, writer, claim):
        return self.pr_turn(writer, api_authority.PR_SLIP_REQUEST, ORCH, {'claim_id': claim})

    def record_claim(self, writer, conn, bundle, pr):
        with self.one_record(conn, 'claim-recorded') as recorded:
            claim = self.claim(writer, pr)
        self.assertEqual(recorded[0].payload['claim_relay_id'], claim)
        self.assertEqual(rows(conn, 'SELECT repository_id, pr, head, head_branch, target_branch,'
                                   ' bundle_id, claimer_seat_id, state FROM merge_claims WHERE id=?',
                              claim), [(REPO, pr, HEAD, BRANCH, TARGET, bundle, PLANNER.seat_id, 'open')])
        self.assertEqual(rows(conn, 'SELECT kind, request_relay_id, reviewer_seat_id'
                                   ' FROM verification_requests WHERE claim_relay_id=?', claim),
                         [('merge', claim, REVIEWER.seat_id)])
        return claim

    def highest(self, conn):
        [(highest,)] = rows(conn, 'SELECT max(number) FROM authority_events WHERE chain_id=?', self.chain)
        return highest

    def drain(self, conn):
        highest = self.highest(conn)
        approval_seal.drain(self.project, self.chain, through=highest)
        self.assertEqual(approval_seal.rendered_through(self.project, self.chain), highest)
        self.assertEqual(approval_seal.counter_head(self.project, self.chain), highest)
        return highest

    def test_all_four_production_writers_record_on_the_first_chain(self):
        with self.serving() as (writer, conn):
            bundle = self.issue_and_bind(conn)
            claim = self.record_claim(writer, conn, bundle, 1)
            with self.one_record(conn, 'merge-requested') as requested:
                answer = self.request_merge(writer, claim)
                self.assertEqual((answer['decision'], answer['code']),
                                 ('held', 'authority.operator-pending'))
            self.assertEqual(requested[0].payload['claim_id'], claim)
            self.assertEqual(rows(conn, 'SELECT seat_id, requested_at FROM merge_requests WHERE claim_id=?',
                                  claim), [(ORCH.seat_id, self.now)])
            with self.one_record(conn, 'merge-go-ahead') as allowed:
                applied = merges.operator_go_ahead(conn, claim, REPO, 1, HEAD, TARGET, 'operator',
                                                   self.now, surface='page', apply_key='migrated-go')
                self.assertEqual(applied.status, 'applied')
            [(slip_id,)] = rows(conn, 'SELECT slip_id FROM merge_intents WHERE claim_id=?'
                                    " AND source='operator' AND surface='page' AND waive=0", claim)
            self.assertEqual(allowed[0].payload['slip_id'], slip_id)
            self.assertEqual(allowed[0].payload['claim_id'], claim)
            self.assertEqual(applied.receipt_id, f'{self.chain}:{allowed[0].number}')
            self.assertEqual(rows(conn, 'SELECT kind, state, repository_id, bundle_id, seat_id'
                                       ' FROM slips WHERE id=?', slip_id),
                             [('merge', 'live', REPO, bundle, ORCH.seat_id)])
            self.assertEqual(rows(conn, 'SELECT revision, event FROM slip_events WHERE slip_id=?', slip_id),
                             [(1, 'issue')])
            self.drain(conn)
            self.assertEqual(self.seal_reports, [])

    def test_intact_migrated_ledger_records_the_next_landing_claim(self):
        with self.serving() as (writer, conn):
            bundle = self.issue_and_bind(conn)
            self.record_claim(writer, conn, bundle, 1)
            self.drain(conn)

    def checkpointed_bytes(self):
        # The serving context already closed the writer and the renderer reader.
        with closing(store_layout.open_ledger(self.root, self.project)) as conn:
            [(busy, frames, written)] = rows(conn, 'PRAGMA wal_checkpoint(FULL)')
            self.assertEqual((busy, frames), (0, written))
        return self.ledger.read_bytes()

    def seal_positions(self):
        return (approval_seal.counter_head(self.project, self.chain),
                approval_seal.rendered_through(self.project, self.chain))

    def assert_reverted(self, *, matches, below):
        with self.serving() as (writer, conn):
            fd = os.open(self.ledger, os.O_RDONLY)
            try:
                self.assertIs(approval_seal.ledger_matches(self.project, self.chain, fd), matches)
            finally:
                os.close(fd)
            positions = self.seal_positions()
            self.assertIs(self.highest(conn) < positions[1], below)
            before = snapshot(conn)
            with self.assertRaises(approvals.RecordsFault) as caught:
                self.claim(writer, 1)
            self.assertEqual(caught.exception.cause, 'authority.store-reverted')
            def probe(current):
                self.assertFalse(current.in_transaction)
                return JobOutcome(False, snapshot(current))

            # Probe the same writer connection after StoreWriter handles the refusal.
            result = writer.submit_callee(self.project, SimpleNamespace(
                files=frozenset({writer.ledger_file(self.project)}), run=probe))
            self.assertEqual(result.value, before)
            self.assertEqual(snapshot(conn), before)
            self.assertEqual(self.seal_positions(), positions)

    def test_byte_equal_replacement_refuses_the_next_landing_claim(self):
        with self.serving() as (writer, conn):
            self.issue_and_bind(conn)
            self.drain(conn)
        original = self.checkpointed_bytes()
        identity = self.ledger.stat()
        replacement = self.ledger.with_suffix('.replacement')
        replacement.write_bytes(original)
        replacement.chmod(identity.st_mode & 0o777)
        os.replace(replacement, self.ledger)
        self.assertFalse(os.path.samestat(self.ledger.stat(), identity))
        self.assertEqual(self.ledger.read_bytes(), original)
        self.assert_reverted(matches=False, below=False)

    def test_in_place_rollback_refuses_the_next_landing_claim(self):
        with self.serving() as (writer, conn):
            bundle = self.issue_and_bind(conn)
            earlier = self.drain(conn)
        original = self.checkpointed_bytes()
        identity = self.ledger.stat()
        with self.serving() as (writer, conn):
            self.record_claim(writer, conn, bundle, 2)
            self.assertEqual(self.drain(conn), earlier + 1)
        self.assertNotEqual(self.checkpointed_bytes(), original)
        with self.ledger.open('r+b') as ledger:
            ledger.write(original)
            ledger.truncate()
        self.assertTrue(os.path.samestat(self.ledger.stat(), identity))
        self.assertEqual(self.ledger.read_bytes(), original)
        self.assert_reverted(matches=True, below=True)
