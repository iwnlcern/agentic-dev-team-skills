"""Claim an existing team's top seat through the local API and writer."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
import errno
from io import StringIO
from itertools import repeat
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from relay_engine import api_client, api_provisioning_service, api_writer, approval_seal, approvals
from relay_engine import identity_import, lifecycle_outbox, provisioning_cli, schema, store_layout
from relay_engine import store_steps, strings, submit
from relay_engine.tests import test_api_relay_read as fixture
from relay_engine.tests.relay_reads_fixtures import _session
from relay_engine.tests.test_submit import draft


TEAM = 'b30dece0-2fd8-7040-96c8-61649fad200c'
TOP = 'c1b4db12-6a9e-719c-8002-7c3a918d2c41'
MEMBER = 'b7c4858f-a89e-7a2b-bfd9-3577a6acac8f'


class ClaimTests(unittest.TestCase):
    setUp = fixture.RelayReadTests.setUp
    start = fixture.RelayReadTests.start
    client = fixture.RelayReadTests.client
    success = fixture.RelayReadTests.success
    refuse = fixture.RelayReadTests.refuse
    write = fixture.RelayReadTests.write
    observe = fixture.RelayReadTests.observe
    submit_relay = fixture.RelayReadTests.submit

    def start_claim(self):
        def seed(conn):
            conn.execute("INSERT INTO team_instances(id,project_id,name,level,opened_at,opened_by)"
                         " VALUES (?,?,'claim-team','pair',1,'operator')", (TEAM, fixture.PROJECT)).close()
            self.seed_seats(conn)
        self.start(seed=seed)

    def seed_seats(self, conn):
        conn.execute("INSERT INTO seats(id,team_instance_id,role,state)"
                     " VALUES (?,?,'planner','vacant'),(?,?,'implementer','vacant')",
                     (TOP, TEAM, MEMBER, TEAM)).close()

    def request(self):
        return dict(role='planner', project='project', team='claim-team',
                    key_id=submit.new_uuid7(next(self.clock)))

    def claim(self, request=None):
        return self.client().call('seat.claim', request if request is not None else self.request())

    def refuse_claim(self, result, cause, code='E_API_CONFLICT'):
        self.refuse(result, code, cause)

    def rows(self, sql, args=()):
        def read(conn):
            with closing(conn.execute(sql, args)) as rows:
                return rows.fetchall()
        return self.observe(read)

    def occupants(self):
        return self.rows('SELECT id,key_id,ended_at FROM seat_occupants WHERE seat_id=?', (TOP,))

    def age_current_key(self, milliseconds):
        self.write(lambda conn: conn.execute(
            'UPDATE seat_occupants SET issued_at=? WHERE seat_id=? AND ended_at IS NULL',
            (next(self.clock) - milliseconds, TOP)).close())

    def test_claim_rules(self):
        self.start_claim()
        requests = [self.request(), self.request()]
        clients = [self.client(), self.client()]
        with ThreadPoolExecutor(2) as pool:
            answers = list(pool.map(lambda pair: pair[0].call('seat.claim', pair[1]),
                                    zip(clients, requests)))
        winners = [i for i, answer in enumerate(answers)
                   if not isinstance(answer, api_client.ApiErrorValue)]
        self.assertEqual(len(winners), 1, answers)
        winner = winners[0]
        self.refuse_claim(answers[1 - winner], 'seat_claimed')
        first = self.success(answers[winner])
        self.assertEqual(first['seat_address'], 'claim-team.planner@project')
        self.assertEqual(self.success(self.claim(requests[winner])), first)
        self.assertEqual([row[1] for row in self.occupants()], [requests[winner]['key_id']])
        with _session(self.ready, 'claim-open', first['key_path']):
            pass
        self.age_current_key(600_000)
        self.refuse_claim(self.claim(), 'seat_in_use')

    def test_claim_rule5_index_order(self):
        self.start_claim()
        first = self.success(self.claim())
        self.age_current_key(600_000)
        old = self.occupants()[0]
        with patch.object(lifecycle_outbox, 'append_seat_row', side_effect=ValueError('fixture')):
            self.refuse_claim(self.claim(), 'handler_fault', 'E_API_INTERNAL')
        self.assertEqual(self.occupants(), [old])
        self.assertTrue(Path(first['key_path']).exists())
        second = self.success(self.claim())
        rows = self.occupants()
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(row[2] is None for row in rows), 1)
        self.assertFalse(Path(first['key_path']).exists())
        self.assertTrue(Path(second['key_path']).exists())

    def test_rule4_ten_minute_boundary_on_fixed_clock(self):
        self.start_claim()
        now = next(self.clock)
        self.clock = repeat(now)
        self.success(self.claim())
        old = self.occupants()[0]
        self.age_current_key(599_999)
        self.refuse_claim(self.claim(), 'seat_claimed')
        self.assertEqual(self.occupants(), [old])
        self.age_current_key(600_000)
        claimed = self.success(self.claim())
        self.assertTrue(Path(claimed['key_path']).is_file())
        self.assertEqual(len(self.occupants()), 2)

    def test_rule5_signed_in_before_replaces_at_once(self):
        self.start_claim()
        first = self.success(self.claim())
        old = self.occupants()[0][0]
        key = api_client.read_key_file(first['key_path'])
        with _session(self.ready, 'claim-r5', first['key_path']) as (client, session_id):
            self.success(client.call('session.end', {
                'key_id': key.key_id, 'key_secret': key.key_secret,
                'session_id': session_id, 'operation_key': 'claim-end',
            }))
        second = self.success(self.claim())
        new = next(row[0] for row in self.occupants() if row[2] is None)
        self.assertNotEqual(new, old)
        self.assertTrue(Path(second['key_path']).is_file())
        events = self.rows(
            'SELECT old_occupant_id,new_occupant_id,actor_kind,actor_occupant_id'
            " FROM lifecycle_outbox WHERE seat_id=? AND subkind='seat_replaced'", (TOP,))
        self.assertEqual(events, [(old, new, 'occupant', new)])

    def test_claim_post_commit_delete_fault_keeps_success(self):
        self.start_claim()
        first = self.success(self.claim())
        old_id, old_key_id, _ = self.occupants()[0]
        self.age_current_key(600_000)
        request = self.request()
        with patch.object(api_provisioning_service.files, 'delete_occupant_files',
                          side_effect=OSError('fixture: post-commit deletion')) as delete:
            result = self.claim(request)
        root = store_layout.resolve_root(self.root)
        delete.assert_called_once_with(str(root), fixture.PROJECT, TOP, old_key_id)
        old = next(row for row in self.occupants() if row[0] == old_id)
        self.assertIsNotNone(old[2])
        self.assertTrue(Path(first['key_path']).is_file())
        key_path = store_layout.key_path(root, fixture.PROJECT, TOP, request['key_id'])
        self.assertEqual(self.success(result), {
            'seat_address': 'claim-team.planner@project', 'key_path': str(key_path),
        })
        self.assertTrue(key_path.is_file())

    def test_claim_actor_is_new_occupant(self):
        self.start_claim()
        with patch.object(lifecycle_outbox, 'append_seat_row', side_effect=ValueError('fixture')):
            self.refuse_claim(self.claim(), 'handler_fault', 'E_API_INTERNAL')
        event = 'SELECT actor_kind,actor_occupant_id,new_occupant_id FROM lifecycle_outbox WHERE seat_id=?'
        self.assertEqual(self.occupants(), [])
        self.assertEqual(self.rows(event, (TOP,)), [])
        self.success(self.claim())
        occupant = self.occupants()[0][0]
        self.assertEqual(self.rows(event, (TOP,)), [('occupant', occupant, occupant)])

    def test_claim_checks_before_rules(self):
        self.start_claim()
        self.refuse_claim(self.claim(self.request() | {'role': 'orchestrator-planner'}),
                          'top_role_mismatch')
        self.write(lambda conn: conn.execute(
            "UPDATE seats SET state='stood-down' WHERE id=?", (TOP,)).close())
        self.refuse_claim(self.claim(), 'seat_stood_down', 'E_API_AUTH')
        def close_team(conn):
            conn.execute("UPDATE seats SET state='vacant' WHERE id=?", (TOP,)).close()
            conn.execute("UPDATE team_instances SET closed_at=2 WHERE id=?", (TEAM,)).close()
        self.write(close_team)
        self.refuse_claim(self.claim(), 'seat_stood_down', 'E_API_AUTH')

    def test_claim_role_mismatch_precedes_occupied_rules(self):
        self.start_claim()
        first = self.success(self.claim())
        mismatch = self.request() | {'role': 'orchestrator-planner'}
        self.refuse_claim(self.claim(mismatch), 'top_role_mismatch')
        with _session(self.ready, 'claim-role-mismatch', first['key_path']):
            self.refuse_claim(self.claim(mismatch), 'top_role_mismatch')

    def test_claim_held_route(self):
        self.start_claim()
        with closing(store_layout.open_catalogue(self.root)) as catalogue, catalogue:
            store_layout.reserve_project(catalogue, MEMBER, 'held-project', next(self.clock),
                                         held_by_job=TEAM)
        request = self.request() | {'project': 'held-project'}
        held = self.claim(request)
        self.refuse_claim(held, 'project_held')
        self.assertEqual(held.remedy, 'use_operator_surface')
        stdout, stderr = StringIO(), StringIO()
        calls = []
        original_call = api_client.ApiClient.call

        def count_calls(client, operation, *args, **kwargs):
            if operation == 'seat.claim':
                calls.append(operation)
            return original_call(client, operation, *args, **kwargs)

        with (patch.object(api_client.ApiClient, 'call', count_calls),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            status = provisioning_cli.run_seat_claim(
                ['planner', '--project', 'held-project', '--team', 'claim-team',
                 '--ready', self.ready.path])
        self.assertEqual(calls, ['seat.claim'])
        self.assertNotEqual(status, 0)
        self.assertEqual(stdout.getvalue(), '')
        self.assertEqual(stderr.getvalue().count('project_held'), 1)

    def assert_claim_cli_success(self, status, stdout, stderr):
        [(occupant, key_id, ended)] = self.occupants()
        self.assertIsNotNone(occupant)
        self.assertIsNone(ended)
        root = store_layout.resolve_root(self.root)
        path = store_layout.key_path(root, fixture.PROJECT, TOP, key_id)
        self.assertTrue(path.is_absolute())
        secret = api_client.read_key_file(path).key_secret
        self.assertFalse(secret in stdout or secret in stderr, 'claim CLI leaked a key secret')
        self.assertEqual(status, 0)
        self.assertEqual(stdout, f'claim-team.planner@project {path}\n')
        self.assertEqual(stderr, '')

    def claim_cli_args(self):
        return ['planner', '--project', 'project', '--team', 'claim-team',
                '--ready', self.ready.path]

    def test_run_seat_claim_success(self):
        self.start_claim()
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = provisioning_cli.run_seat_claim(self.claim_cli_args())
        self.assert_claim_cli_success(status, stdout.getvalue(), stderr.getvalue())

    def test_adt_seat_group_claim_success(self):
        self.start_claim()
        launcher = Path(__file__).resolve().parents[2] / 'adt'
        proc = subprocess.run([sys.executable, str(launcher), 'seat', 'claim', *self.claim_cli_args()],
                              capture_output=True, text=True, timeout=20)
        self.assert_claim_cli_success(proc.returncode, proc.stdout, proc.stderr)

    def test_migrated_vacant_top_seat_claimed(self):
        project = submit.new_uuid7(next(self.clock))

        def rows(conn, query, args=()):
            with closing(conn.execute(query, args)) as cursor:
                return cursor.fetchall()

        with closing(sqlite3.connect(self.base / 'migrated-import.db')) as source:
            source.execute('PRAGMA foreign_keys=ON').close()
            schema.init_v3(source)
            with source:
                source.execute('BEGIN IMMEDIATE').close()
                identity_import.import_identities_step(source, project_id=project,
                    project_name='project', created_at=1,
                    instances=(identity_import.ImportedTeamInstance(
                        TEAM, 'claim-team', 'pair', None, 1, None),),
                    seats=(identity_import.ImportedSeat(TOP, TEAM, 'planner'),
                           identity_import.ImportedSeat(MEMBER, TEAM, 'implementer')),
                    top_seat_id=TOP)
            teams = rows(source, 'SELECT * FROM team_instances WHERE project_id=? ORDER BY id', (project,))
            seats = rows(source, 'SELECT * FROM seats WHERE team_instance_id=? ORDER BY id', (TEAM,))
            [(top,)] = rows(source, 'SELECT top_seat_id FROM projects WHERE id=?', (project,))

        def prepare(root):
            with closing(store_layout.open_ledger(root, project)) as conn, conn:
                conn.execute('BEGIN IMMEDIATE').close()
                conn.executemany('INSERT INTO team_instances VALUES (?,?,?,?,?,?,?,?)', teams).close()
                conn.executemany('INSERT INTO seats VALUES (?,?,?,?)', seats).close()
                conn.execute('UPDATE projects SET top_seat_id=? WHERE id=?', (top, project)).close()
                self.assertEqual(rows(conn, 'SELECT * FROM team_instances WHERE project_id=? ORDER BY id',
                                      (project,)), teams)
                self.assertEqual(rows(conn, 'SELECT * FROM seats WHERE team_instance_id=? ORDER BY id',
                                      (TEAM,)), seats)
                self.assertEqual(rows(conn, 'SELECT top_seat_id FROM projects WHERE id=?', (project,)),
                                 [(top,)])
                self.assertEqual(rows(conn, 'SELECT state FROM seats WHERE team_instance_id=? ORDER BY id',
                                      (TEAM,)), [('vacant',), ('vacant',)])
                self.assertEqual(rows(conn, 'SELECT count(*) FROM approval_chains WHERE project_id=?',
                                      (project,)), [(1,)])

        receipt = fixture.admitted_store_fixture(self.root, project,
                                                 project_name='project', seed=prepare).receipt
        with patch.object(fixture, 'PROJECT', project):
            self.start(receipt=receipt)
        claim = self.success(self.claim())
        with _session(self.ready, 'migrated-top', claim['key_path']) as (client, _):
            boot = self.submit_relay(client, draft(to='claim-team.implementer', subject='Boot', body='Open this\n'), 'boot')
            issued = self.success(client.call('seat.issue', {
                'seat_address': 'claim-team.implementer@project', 'skill': 'adt-pair:pair-implementer',
                'key_id': submit.new_uuid7(next(self.clock)), 'boot_relay_id': boot['relay_id'],
            }))
        self.assertEqual(issued['seat_address'], 'claim-team.implementer@project')

    def test_rule4_clock_set_back(self):
        self.start_claim()
        self.success(self.claim())
        old = self.occupants()
        self.age_current_key(-1_000)
        self.refuse_claim(self.claim(), 'seat_claimed')
        self.assertEqual(self.occupants(), old)


class CreateRouteFaultTests(unittest.TestCase):
    """A records or seal fault while seat.claim creates a project (create-route note r9)."""

    setUp = fixture.RelayReadTests.setUp
    success = fixture.RelayReadTests.success
    refuse = fixture.RelayReadTests.refuse

    def start(self):
        seal = self.enterContext(ExitStack())
        fixture.RelayReadTests.start(self)
        seal.enter_context(approval_seal.install_for_root(
            (self.base / 'served-seal').resolve(),
            clock_ms=lambda: next(self.clock), report=lambda _: None))
        # After a fault no writer holds the ledger, so the tests learn each chain at its mint.
        self.minted = []
        real = approvals.mint_chain

        def mint_chain(conn, project_id, **kwargs):
            chain = real(conn, project_id, **kwargs)
            self.minted.append((project_id, chain))
            return chain

        self.enterContext(patch.object(approvals, 'mint_chain', side_effect=mint_chain))

    def request(self, name):
        return dict(role='planner', project=name, team='new-team',
                    key_id=submit.new_uuid7(next(self.clock)))

    def claim(self, request):
        with closing(api_client.ApiClient.open(self.ready)) as client:
            return client.call('seat.claim', request)

    def chains(self, project):
        return [chain for owner, chain in self.minted if owner == project]

    def state(self, name):
        """The route, the seal folder and the seal's first pointer for one name."""
        with closing(store_layout.open_catalogue_readonly(self.root)) as conn:
            [(project, route)] = conn.execute(
                'SELECT project_id,state FROM project_routes WHERE name=?', (name,)).fetchall()
        folder = approval_seal.folder_state(project)
        pointer = None if folder == 'absent' else approval_seal.current_chain(project)
        return project, route, folder, pointer

    def reverted(self, answer):
        self.assertIsInstance(answer, api_client.ApiErrorValue, answer)
        self.assertEqual((answer.code, answer.cause.get('engine_code')),
                         ('E_API_ADMISSION', 'E-AUTHORITY-STORE-REVERTED'), answer)

    def faulted(self, answer):
        self.refuse(answer, 'E_API_INTERNAL', 'handler_fault')

    def unbound_after_fault(self, name, folder):
        project, route, actual_folder, pointer = self.state(name)
        self.assertEqual((route, actual_folder, pointer), ('creating', folder, None))
        [chain] = self.chains(project)
        return project, chain

    def retried(self, name, request, project, chain):
        self.success(self.claim(request))
        self.assertEqual(self.state(name), (project, 'active', 'present', chain))
        self.assertEqual(self.chains(project), [chain])
        with closing(store_layout.open_ledger_readonly(self.root, project)) as conn:
            self.assertEqual(conn.execute('SELECT chain_id FROM approval_chains').fetchall(), [(chain,)])

    # Red first.

    def test_store_reverted_refused(self):
        self.start()
        request = self.request('reverted')
        with patch.object(store_steps, 'ensure_first_pointer',
                          side_effect=approvals.RecordsFault('authority.store-reverted')):
            self.reverted(self.claim(request))
        project, chain = self.unbound_after_fault('reverted', 'absent')
        self.retried('reverted', request, project, chain)

    def test_seal_unusable_unbound_unavailable(self):
        self.start()
        unusable = approval_seal.SealUnusable('folder_unusable', None)
        cases = (('absent', patch.object(approval_seal, 'set_current', side_effect=unusable)),
                 ('present', patch.object(approval_seal.SealService, '_write_pointer',
                                          side_effect=unusable)))
        for folder, force in cases:
            with self.subTest(folder=folder):
                name = 'unusable-' + folder
                request = self.request(name)
                with force:
                    self.refuse(self.claim(request), 'E_API_UNAVAILABLE', 'seal_unusable')
                project, chain = self.unbound_after_fault(name, folder)
                self.retried(name, request, project, chain)

    # Controls, the same answer on the base and after.

    def test_foreign_pointer_stays_internal(self):
        self.start()
        now = next(self.clock)
        project = submit.new_uuid7(now)
        with closing(store_layout.open_catalogue(self.root)) as conn, conn:
            store_layout.reserve_project(conn, project, 'foreign', now)
        foreign = submit.new_uuid7(next(self.clock))
        scratch = self.base / 'foreign-ledger'
        scratch.touch(mode=0o600)
        fd = os.open(scratch, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        approval_seal.set_current(project, foreign, ledger_fd=fd, expected=None, bind='first')
        request = self.request('foreign')
        for _ in range(2):
            # ensure_first_pointer raises store-reverted itself: the pointer names another chain.
            self.faulted(self.claim(request))
            self.assertEqual(self.state('foreign'), (project, 'creating', 'present', foreign))
        self.assertEqual(len(self.chains(project)), 1)

    def test_held_route_stays_internal(self):
        self.start()
        request = self.request('held')
        holder = submit.new_uuid7(next(self.clock))
        real = api_writer.StoreWriter.request_project_create

        def create(writer, name, now_ms):
            try:
                return real(writer, name, now_ms)
            except approvals.RecordsFault:
                # A job takes the creating route after the fault and before the route reads it.
                with closing(store_layout.open_catalogue(self.root)) as conn, conn:
                    conn.execute('UPDATE project_routes SET held_by_job=? WHERE name=?',
                                 (holder, name)).close()
                raise

        with patch.object(store_steps, 'ensure_first_pointer',
                          side_effect=approvals.RecordsFault('authority.store-reverted')), \
                patch.object(api_writer.StoreWriter, 'request_project_create', autospec=True,
                             side_effect=create):
            self.faulted(self.claim(request))
        project, route, folder, pointer = self.state('held')
        self.assertEqual((route, folder, pointer, len(self.chains(project))), ('creating', 'absent', None, 1))
        with closing(store_layout.open_catalogue_readonly(self.root)) as conn:
            self.assertEqual(conn.execute('SELECT held_by_job FROM project_routes WHERE name=?',
                                          ('held',)).fetchall(), [(holder,)])

    def test_seal_unreadable_folder_stays_internal(self):
        self.start()
        request = self.request('unreadable')
        with patch.object(store_steps, 'ensure_first_pointer',
                          side_effect=approvals.RecordsFault('authority.store-reverted')), \
                patch.object(approval_seal, 'folder_state', return_value='unreadable'), \
                patch.object(approval_seal, 'current_chain', return_value=None):
            self.faulted(self.claim(request))
        project, chain = self.unbound_after_fault('unreadable', 'absent')
        self.retried('unreadable', request, project, chain)

    def test_read_raise_reports_one_diagnostic(self):
        self.start()
        self.addCleanup(strings.set_diagnostic_sink, None)
        for sink in ('recording', 'raising'):
            with self.subTest(sink=sink):
                seen = []

                def record(error):
                    seen.append(error)
                    if sink == 'raising':
                        raise OSError('sink failed')

                strings.set_diagnostic_sink(record)
                broken = RuntimeError('read failed')
                name = 'diagnosed-' + sink
                with patch.object(store_steps, 'ensure_first_pointer',
                                  side_effect=approvals.RecordsFault('authority.store-reverted')), \
                        patch.object(approval_seal, 'folder_state', side_effect=broken):
                    self.faulted(self.claim(self.request(name)))
                strings.set_diagnostic_sink(None)
                self.assertEqual(seen, [broken])
                self.assertEqual(self.state(name)[1:], ('creating', 'absent', None))

    def test_seal_unusable_after_link_stays_internal(self):
        self.start()
        request = self.request('after-link')
        real = os.unlink
        stopped = []

        def unlink(path, *args, **kwargs):
            # The pointer is linked; its temporary name is removed next.
            if isinstance(path, str) and path.startswith('.creating-pointer.') and not stopped:
                stopped.append(path)
                raise OSError(errno.EIO, 'forced after link')
            return real(path, *args, **kwargs)

        with patch.object(approval_seal.os, 'unlink', unlink):
            self.faulted(self.claim(request))
        self.assertEqual(len(stopped), 1)
        project, route, folder, pointer = self.state('after-link')
        [chain] = self.chains(project)
        self.assertEqual((route, folder, pointer), ('creating', 'present', chain))
        self.retried('after-link', request, project, chain)

    def test_seal_read_fault_stays_internal(self):
        self.start()
        request = self.request('read-fault')
        real = approval_seal.folder_state
        calls = []

        def folder_state(project):
            calls.append(project)
            if len(calls) > 1:
                raise approval_seal.SealUnusable('folder_unusable', None)
            return real(project)

        with patch.object(approval_seal, 'set_current',
                          side_effect=approval_seal.SealUnusable('folder_unusable', None)), \
                patch.object(approval_seal, 'folder_state', side_effect=folder_state):
            self.faulted(self.claim(request))
        project, chain = self.unbound_after_fault('read-fault', 'absent')
        self.retried('read-fault', request, project, chain)

    def test_other_mapped_cause_stays_internal(self):
        self.start()
        self.assertIsNotNone(approvals.records_refusal(
            approvals.RecordsFault('authority.counter-behind'), 'p'))
        request = self.request('counter-behind')
        with patch.object(approvals, '_current_chain',
                          side_effect=approvals.RecordsFault('authority.counter-behind')):
            self.faulted(self.claim(request))
        project, chain = self.unbound_after_fault('counter-behind', 'absent')
        self.retried('counter-behind', request, project, chain)

    def test_unmapped_records_cause_stays_internal(self):
        self.start()
        self.assertIsNone(approvals.records_refusal(
            approvals.RecordsFault('authority.transaction-required'), 'p'))
        request = self.request('unmapped')
        with patch.object(approvals, 'mint_chain',
                          side_effect=approvals.RecordsFault('authority.transaction-required')):
            self.faulted(self.claim(request))
        project, route, folder, pointer = self.state('unmapped')
        self.assertEqual((route, folder, pointer, self.chains(project)), ('creating', 'absent', None, []))
        self.success(self.claim(request))
        [chain] = self.chains(project)
        self.assertEqual(self.state('unmapped'), (project, 'active', 'present', chain))

    def test_join_fault_stays_internal(self):
        self.start()
        real = approval_seal.folder_state
        joined = set()

        def folder_state(project):
            # Discrimination only: the bound pointer alone would already answer handler_fault.
            return 'absent' if project in joined else real(project)

        faults = (('records', approvals.RecordsFault('authority.store-reverted')),
                  ('seal', approval_seal.SealUnusable('folder_unusable', None)))
        for kind, fault in faults:
            with self.subTest(fault=kind):
                def join(writer, project):
                    joined.add(project)
                    raise fault

                name = 'join-' + kind
                with patch.object(approval_seal, 'folder_state', side_effect=folder_state), \
                        patch.object(api_writer.StoreWriter, 'join_project', autospec=True,
                                     side_effect=join):
                    self.faulted(self.claim(self.request(name)))
                with closing(store_layout.open_catalogue_readonly(self.root)) as conn:
                    [(project, route)] = conn.execute(
                        'SELECT project_id,state FROM project_routes WHERE name=?', (name,)).fetchall()
                self.assertEqual(route, 'active')
                self.assertIn(project, joined)

    def test_store_reverted_pointer_bound_stays_internal(self):
        self.start()
        request = self.request('bound')
        real = approval_seal.SealService._report
        fired = []

        def report(service, project, chain, cause, errno_name=None):
            # set_current reports success only after the pointer write.
            if cause is None and chain is not None and not fired:
                fired.append(chain)
                raise approvals.RecordsFault('authority.store-reverted')
            return real(service, project, chain, cause, errno_name)

        with patch.object(approval_seal.SealService, '_report', autospec=True, side_effect=report):
            self.faulted(self.claim(request))
        project, route, folder, pointer = self.state('bound')
        [chain] = self.chains(project)
        self.assertEqual((route, folder, pointer, fired), ('creating', 'present', chain, [chain]))
        self.retried('bound', request, project, chain)
