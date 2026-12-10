"""Delta 8 creation: real turns, crash boundaries and admission side effects."""
from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest import mock
from uuid import uuid4

from relay_engine import approval_seal as seal
from relay_engine import approvals, seal_slots, store_layout, store_steps
from relay_engine.store_create import Creation, CreationHeld, create_project, finish_creation
from relay_engine.tests import records_seal


P = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
J = '00000000-0001-7000-8000-000000000001'
Declared = store_steps.Declared


def outcome(fn):
    try:
        return fn()
    except Exception as error:
        return error


def snapshot(root):
    return [(str(p.relative_to(root)),
             hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
            for p in sorted(Path(root).rglob('*'))
            if not p.name.endswith(('-wal', '-shm'))]


class RecordingTurns:
    def __init__(self, inner):
        self.inner = inner
        self.turns = []

    def run(self, declared, body, *, fence_project=None):
        self.turns.append(declared)
        return self.inner.run(declared, body, fence_project=fence_project)


class Crash(Exception):
    pass


class CrashingTurns:
    def __init__(self, inner, crash_at):
        self.inner, self.crash_at = inner, crash_at
        self.writes = 0

    def run(self, declared, body, *, fence_project=None):
        written = (declared.catalogue == 'written'
                   or any(v in ('written', 'created') for v in declared.ledgers.values()))
        if written:
            self.writes += 1
        point = self.writes

        def wrapped(conns):
            value = body(conns)
            if written and self.crash_at == f'before-{point}':
                raise Crash()
            return value

        value = self.inner.run(declared, wrapped, fence_project=fence_project)
        if written and self.crash_at == f'after-{point}':
            raise Crash()
        return value


@contextmanager
def wal_write_holder(path, release):
    ready = threading.Event()
    errors = []

    def hold():
        try:
            with closing(sqlite3.connect(path)) as conn:
                conn.execute('BEGIN IMMEDIATE').close()
                ready.set()
                if not release.wait(timeout=12):
                    raise AssertionError('WAL test holder was not released')
                conn.commit()
        except Exception as error:
            errors.append(error)
            ready.set()

    worker = threading.Thread(target=hold)
    worker.start()
    try:
        if not ready.wait(timeout=8):
            raise AssertionError('WAL test holder did not acquire its lock')
        if errors:
            raise errors[0]
        yield
    finally:
        release.set()
        worker.join(timeout=13)
        if worker.is_alive():
            raise AssertionError('WAL test holder did not finish')
        if errors:
            raise errors[0]


def database_value(conn, sql):
    with closing(conn.execute(sql)) as cursor:
        return cursor.fetchone()[0]


class TestCreateProject(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'store'
        store_layout.open_catalogue(self.root).close()
        records_seal._binding(self)

    def fresh(self, label):
        root = Path(self.tmp.name) / label
        store_layout.open_catalogue(root).close()
        return root

    def rows(self, root, *, ledger=False):
        path = store_layout.ledger_path(root, P) if ledger else store_layout.catalogue_path(root)
        with closing(sqlite3.connect(path)) as conn:
            if ledger:
                return conn.execute('SELECT id, name, created_at FROM projects').fetchall()
            return conn.execute(
                'SELECT project_id, name, state, created_at, held_by_job FROM project_routes').fetchall()

    def ledger_rows(self, root, project):
        with closing(sqlite3.connect(store_layout.ledger_path(root, project))) as conn:
            return conn.execute('SELECT id, name, created_at FROM projects').fetchall()

    def fixture(self, root, *, holder=None, active=False, ledger=False, row=False):
        def reserve(conns):
            store_layout.reserve_project(conns['catalogue'], P, 'example', 1000,
                                         held_by_job=holder)
            if active:
                store_layout.activate_project(conns['catalogue'], P)
        store_steps.DirectTurns(root).run(Declared('written', {}), reserve)
        if ledger:
            conn = store_layout.open_ledger(root, P, create=True)
            try:
                if row:
                    conn.execute('INSERT INTO projects(id, name, created_at) VALUES (?, ?, ?)',
                                 (P, 'example', 1000)).close()
                    conn.commit()
            finally:
                conn.close()

    def chains(self, root, project):
        with closing(sqlite3.connect(store_layout.ledger_path(root, project))) as conn:
            with closing(conn.execute(
                    'SELECT chain_id, predecessor_chain_id, settle_job_id FROM approval_chains'
                    ' WHERE project_id=?', (project,))) as cursor:
                return cursor.fetchall()

    def point(self, root, project, chain):
        fd = os.open(store_layout.ledger_path(root, project), os.O_RDONLY)
        try:
            seal.set_current(project, chain, ledger_fd=fd, expected=None, bind='first')
        finally:
            os.close(fd)

    def test_creation_mints_one_first_chain(self):
        activate = store_layout.activate_project

        def check_pointer(conn, project):
            rows = self.chains(self.root, project)
            self.assertEqual(len(rows), 1, "first chain must exist before activation")
            row = rows[0]
            self.assertEqual(row[1:], (None, None))
            self.assertEqual(seal.current_chain(project), row[0])
            self.assertEqual(self.rows(self.root)[0][2], 'creating')
            return activate(conn, project)

        with mock.patch.object(store_layout, 'activate_project', side_effect=check_pointer):
            result = create_project(store_steps.DirectTurns(self.root), 'example', now_ms=1000)
        chain, _, _ = self.chains(self.root, result.project_id)[0]
        with closing(sqlite3.connect(store_layout.ledger_path(self.root, result.project_id))) as conn:
            self.assertEqual(database_value(conn, 'SELECT count(*) FROM restore_cancels'), 0)
            self.assertEqual([(row.number, row.kind)
                              for row in approvals.events_after(conn, result.project_id, chain, -1)],
                             [(0, 'chain-start')])
        self.assertEqual(self.rows(self.root)[0][2], 'active')

    def test_creation_pointer_cases(self):
        binding = records_seal._binding(self)
        cases = ('matching', 'matching-with-damaged-high-water', 'unset', 'other', 'damaged',
                 'advanced', 'unreadable', 'wrong-ledger', 'damaged-high-water')
        for case in cases:
            with self.subTest(case=case):
                root = self.fresh(case)
                project = str(uuid4())
                turns = store_steps.DirectTurns(root)
                turns.run(Declared('written', {}), lambda c: store_layout.reserve_project(
                    c['catalogue'], project, 'example', 1000))

                def step2(conns):
                    conn = conns[project]
                    conn.execute('INSERT INTO projects(id, name, created_at) VALUES (?, ?, ?)',
                                 (project, 'example', 1000)).close()
                    return approvals.mint_chain(conn, project, predecessor=None, job_id=None)

                chain = turns.run(Declared('read', {project: 'created'}), step2)
                folder = binding.directory / 'seal' / 'projects' / project
                if case not in ('unset', 'wrong-ledger'):
                    self.point(root, project, str(uuid4()) if case == 'other' else chain)
                if case == 'damaged':
                    (folder / 'pointer').write_bytes(b'invalid')
                elif case == 'unreadable':
                    (folder / (chain + '.counter')).write_bytes(b'invalid')
                elif case in ('matching-with-damaged-high-water', 'damaged-high-water'):
                    (folder / (chain + '.high-water')).write_bytes(b'invalid')
                    if case == 'damaged-high-water':
                        (folder / 'pointer').unlink()
                elif case == 'advanced':
                    fd = os.open(folder / (chain + '.counter'), os.O_RDWR)
                    try:
                        state = seal_slots.read_slots(
                            fd, kind=seal_slots.ItemKind.COUNTER, binding=(project, chain), ledger_identity=None)
                        seal_slots.write_next(fd, state, value=1)
                    finally:
                        os.close(fd)
                    (folder / 'pointer').unlink()
                elif case == 'wrong-ledger':
                    other = self.fresh('other-ledger-file')
                    store_layout.open_ledger(other, project, create=True).close()
                    self.point(other, project, chain)
                    (folder / 'pointer').unlink()

                before = snapshot(root), snapshot(folder)
                with mock.patch.object(seal, 'set_current', wraps=seal.set_current) as set_current:
                    if case in ('matching', 'matching-with-damaged-high-water', 'unset'):
                        finish_creation(turns, project)
                        self.assertEqual(self.rows(root)[0][2], 'active')
                        self.assertEqual(seal.folder_state(project), 'present')
                        self.assertEqual(seal.current_chain(project), chain)
                        if case != 'unset':
                            set_current.assert_not_called()
                        else:
                            self.assertEqual(set_current.call_args.args, (project, chain))
                            self.assertIsNone(set_current.call_args.kwargs['expected'])
                            self.assertEqual(set_current.call_args.kwargs['bind'], 'first')
                    else:
                        with self.assertRaisesRegex(approvals.RecordsFault, 'authority.store-reverted'):
                            finish_creation(turns, project)
                        self.assertEqual((snapshot(root), snapshot(folder)), before)
                        self.assertEqual(self.rows(root)[0][2], 'creating')
                        if case not in ('advanced', 'wrong-ledger', 'damaged-high-water'):
                            set_current.assert_not_called()
                self.assertEqual(self.chains(root, project), [(chain, None, None)])

    def test_creation_propagates_unusable_seal_folder(self):
        self.fixture(self.root, ledger=True, row=True)
        turns = store_steps.DirectTurns(self.root)
        chain = turns.run(Declared('read', {P: 'created'}), lambda c:
                          approvals.mint_chain(c[P], P, predecessor=None, job_id=None))
        self.point(self.root, P, chain)
        binding = records_seal._binding(self)
        folder = binding.directory / 'seal' / 'projects' / P
        before = snapshot(self.root), snapshot(folder)
        initial_mode = folder.stat().st_mode & 0o777
        folder.chmod(0)
        try:
            self.assertEqual(seal.folder_state(P), 'unreadable')
            with mock.patch.object(seal, 'set_current', wraps=seal.set_current) as set_current:
                with self.assertRaises(seal.SealUnusable) as caught:
                    finish_creation(turns, P)
                self.assertEqual(caught.exception.cause, 'folder_unusable')
                set_current.assert_not_called()
        finally:
            folder.chmod(initial_mode)
        self.assertEqual((snapshot(self.root), snapshot(folder)), before)
        self.assertEqual(self.rows(self.root)[0][2], 'creating')
        self.assertEqual(self.chains(self.root, P), [(chain, None, None)])

    def pre_chain_restore(self):
        self.fixture(self.root, ledger=True, row=True)
        path = store_layout.ledger_path(self.root, P)
        old_ledger = Path(self.tmp.name) / 'pre-chain.sqlite3'
        with closing(sqlite3.connect(path)) as live, closing(sqlite3.connect(old_ledger)) as saved:
            live.backup(saved)

        def restore():
            with closing(sqlite3.connect(old_ledger)) as saved, closing(sqlite3.connect(path)) as live:
                saved.backup(live)

        return restore

    def test_activation_refuses_ledger_with_no_first_chain(self):
        restore = self.pre_chain_restore()
        root = self.root
        turns = store_steps.DirectTurns(root)
        cut_snapshot = None

        class ReplacedAfterStep2:
            created_turns = 0

            def run(self, declared, body, *, fence_project=None):
                nonlocal cut_snapshot
                if declared.ledgers.get(P) == 'created':
                    self.created_turns += 1
                    if self.created_turns == 2:
                        restore()
                        cut_snapshot = snapshot(root)
                return turns.run(declared, body, fence_project=fence_project)

        with self.assertRaisesRegex(approvals.RecordsFault, 'authority.store-reverted'):
            finish_creation(ReplacedAfterStep2(), P)
        self.assertEqual(snapshot(self.root), cut_snapshot)
        self.assertEqual(self.rows(self.root)[0][2], 'creating')
        self.assertEqual(seal.folder_state(P), 'absent')

    def test_ledger_replaced_after_pointer_refuses_first_record(self):
        restore = self.pre_chain_restore()
        root = self.root
        turns = store_steps.DirectTurns(root)
        first_chain = None
        chains = self.chains

        class ReplacedBeforeActivation:
            def run(self, declared, body, *, fence_project=None):
                nonlocal first_chain
                if declared.catalogue == 'written':
                    [(first_chain, _, _)] = chains(root, P)
                    restore()
                return turns.run(declared, body, fence_project=fence_project)

        finish_creation(ReplacedBeforeActivation(), P)
        self.assertNotEqual(seal.folder_state(P), 'absent', 'the pointer step did not run')
        self.assertEqual(seal.current_chain(P), first_chain,
                         'creation must retain the pointer to its first chain')
        self.assertEqual(self.rows(root)[0][2], 'active')
        path = store_layout.ledger_path(root, P)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute('BEGIN IMMEDIATE').close()
            with self.assertRaises(approvals.RecordsFault) as refused:
                approvals.record(conn, P, 'slip-revoked', {'slip_id': 'creation-witness'})
            self.assertEqual(refused.exception.cause, 'authority.chain-missing')
            self.assertEqual(database_value(conn, 'SELECT count(*) FROM authority_events'), 0)
            conn.rollback()
            self.assertEqual(database_value(conn, 'SELECT count(*) FROM authority_events'), 0)

    def test_creation_resumes_across_its_boundaries(self):
        service = seal._installed()
        for point in ('after-2', 'before-3', 'counter-link'):
            with self.subTest(point=point):
                root = self.fresh(point)
                turns = store_steps.DirectTurns(root)
                if point == 'counter-link':
                    # The real set_current runs up to writing the pointer; its slots remain.
                    with mock.patch.object(service, '_write_pointer', side_effect=Crash):
                        with self.assertRaises(Crash):
                            create_project(turns, 'example', now_ms=1000)
                else:
                    with self.assertRaises(Crash):
                        create_project(CrashingTurns(turns, point), 'example', now_ms=1000)
                project, _, state, _, _ = self.rows(root)[0]
                self.assertEqual(state, 'creating')
                rows = self.chains(root, project)
                self.assertEqual(len(rows), 1, "the step-2 commit must retain one chain")
                first = rows[0]
                if point == 'after-2':
                    self.assertEqual(seal.folder_state(project), 'absent')
                elif point == 'counter-link':
                    self.assertEqual(seal.counter_head(project, first[0]), 0)
                    self.assertIsNone(seal.current_chain(project))
                else:
                    self.assertEqual(seal.current_chain(project), first[0])

                self.assertEqual(create_project(turns, 'example', now_ms=2000), Creation(project, 'resumed'))
                self.assertEqual(self.rows(root)[0][2], 'active')
                self.assertEqual(self.chains(root, project), [first])
                self.assertEqual(seal.current_chain(project), first[0])
                path = store_layout.ledger_path(root, project)
                with closing(sqlite3.connect(path)) as conn:
                    conn.execute('BEGIN IMMEDIATE').close()
                    self.assertEqual(approvals.record(
                        conn, project, 'slip-revoked', {'slip_id': 'creation-witness'}), 1)
                    approvals.commit(conn)
                    self.assertEqual([(row.number, row.kind)
                                      for row in approvals.events_after(conn, project, first[0], -1)],
                                     [(0, 'chain-start'), (1, 'slip-revoked')])

    def test_create_from_nothing(self):
        # Break: omitting reservation, project row or activation.
        value = create_project(store_steps.DirectTurns(self.root), 'example', now_ms=1000)
        self.assertIsInstance(value, Creation)
        self.assertEqual(value.outcome, 'created')
        self.assertEqual(self.rows(self.root), [(value.project_id, 'example', 'active', 1000, None)])
        self.assertEqual(self.ledger_rows(self.root, value.project_id),
                         [(value.project_id, 'example', 1000)])

    def test_create_crash_points_resume(self):
        # Retry creates before reservation, resumes through the pointer turn,
        # and reports active after activation.
        cases = [('before-1', 'created'), ('after-1', 'resumed'),
                 ('before-2', 'resumed'), ('after-2', 'resumed'),
                 ('before-3', 'resumed'), ('after-3', 'resumed'), ('after-4', 'active')]
        for point, expected in cases:
            with self.subTest(point=point):
                root = self.fresh(point)
                first = outcome(lambda: create_project(
                    CrashingTurns(store_steps.DirectTurns(root), point), 'example', now_ms=1000))
                self.assertIsInstance(first, Crash)
                committed_chain = None
                if point in ('after-2', 'before-3', 'after-3', 'after-4'):
                    project, _, state, _, _ = self.rows(root)[0]
                    [(committed_chain, _, _)] = self.chains(root, project)
                    self.assertEqual(state, 'active' if point == 'after-4' else 'creating')
                    if point in ('after-3', 'after-4'):
                        self.assertEqual(seal.current_chain(project), committed_chain)
                second = outcome(lambda: create_project(
                    store_steps.DirectTurns(root), 'example', now_ms=2000))
                routes = self.rows(root)
                self.assertEqual(len(routes), 1)
                self.assertEqual(routes[0][2], 'active')
                project = routes[0][0]
                projects = self.ledger_rows(root, project)
                self.assertEqual(len(projects), 1)
                self.assertEqual(projects[0][0], project)
                self.assertIsInstance(second, Creation)
                self.assertEqual(second.outcome, expected)
                self.assertEqual(second.project_id, project)
                self.assertEqual(routes[0][3], 2000 if point == 'before-1' else 1000)
                [(chain, _, _)] = self.chains(root, project)
                if committed_chain is not None:
                    self.assertEqual(chain, committed_chain)
                self.assertEqual(seal.current_chain(project), chain)
                before = snapshot(root)
                third = outcome(lambda: create_project(
                    store_steps.DirectTurns(root), 'example', now_ms=3000))
                self.assertEqual(snapshot(root), before)
                self.assertEqual(third, Creation(project, 'active'))

    def test_create_active_is_read_only(self):
        # Break: continuing an active name into the finish turns.
        first = create_project(store_steps.DirectTurns(self.root), 'example', now_ms=1000)
        before = snapshot(self.root)
        turns = RecordingTurns(store_steps.DirectTurns(self.root))
        value = outcome(lambda: create_project(turns, 'example', now_ms=2000))
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual(turns.turns, [Declared('written', {})])
        self.assertEqual(value, Creation(first.project_id, 'active'))

    def test_create_held_refuses(self):
        # C2: extra route-check turn; C4: forbidden row and activation.
        for ledger in (False, True):
            with self.subTest(ledger=ledger):
                root = self.fresh(f'held-{ledger}')
                self.fixture(root, holder=J, ledger=ledger)
                before = snapshot(root)
                turns = RecordingTurns(store_steps.DirectTurns(root))
                value = outcome(lambda: create_project(turns, 'example', now_ms=2000))
                self.assertEqual(snapshot(root), before)
                self.assertEqual(turns.turns, [Declared('written', {})])
                self.assertIsInstance(value, CreationHeld)
                self.assertEqual(value.name, 'example')

    def test_finish_by_id_for_reconciler(self):
        # Break: treating a present schema/row as sufficient without activation.
        for ledger in (False, True):
            with self.subTest(ledger=ledger):
                # Each independent Store owns a different temporary seal.
                records_seal.retire(self)
                records_seal._binding(self)
                root = self.fresh(f'reconcile-{ledger}')
                self.fixture(root, ledger=ledger, row=ledger)
                self.assertIsNone(finish_creation(store_steps.DirectTurns(root), P))
                self.assertEqual(self.rows(root), [(P, 'example', 'active', 1000, None)])
                self.assertEqual(self.rows(root, ledger=True), [(P, 'example', 1000)])

    def test_finish_by_id_active_is_read_only(self):
        # C5: active must return before any ledger open or activation turn.
        for holder in (None, J):
            for ledger in (False, True):
                with self.subTest(holder=holder, ledger=ledger):
                    root = self.fresh(f'active-{holder}-{ledger}')
                    self.fixture(root, holder=holder, active=True, ledger=ledger, row=ledger)
                    before = snapshot(root)
                    turns = RecordingTurns(store_steps.DirectTurns(root))
                    value = outcome(lambda: finish_creation(turns, P))
                    self.assertEqual(snapshot(root), before)
                    self.assertEqual(turns.turns, [Declared('read', {})])
                    self.assertIsNone(value)

    def test_finish_by_id_refuses_without_effect(self):
        # C3: a late re-check cannot undo created folders or the extra turn.
        for held in (False, True):
            for ledger in (False, True):
                with self.subTest(held=held, ledger=ledger):
                    root = self.fresh(f'refused-{held}-{ledger}')
                    if held:
                        self.fixture(root, holder=J, ledger=ledger)
                    elif ledger:
                        store_layout.open_ledger(root, P, create=True).close()
                    before = snapshot(root)
                    turns = RecordingTurns(store_steps.DirectTurns(root))
                    value = outcome(lambda: finish_creation(turns, P))
                    self.assertEqual(snapshot(root), before)
                    self.assertEqual(turns.turns, [Declared('read', {})])
                    if held:
                        self.assertIsInstance(value, CreationHeld)
                        self.assertEqual(value.name, 'example')
                    else:
                        self.assertIsInstance(value, store_layout.RouteUnavailable)
                        self.assertEqual(value.cause, 'not-found')

    def new_rollback_db(self, label):
        path = Path(self.tmp.name) / label
        with closing(sqlite3.connect(path)) as conn:
            conn.execute('CREATE TABLE seed(value)').close()
            self.assertEqual(database_value(conn, 'PRAGMA journal_mode'), 'delete')
        return path

    def test_configure_waits_for_a_write_holder(self):
        path = self.new_rollback_db('wal-write-holder.sqlite3')
        release = threading.Event()
        retried = threading.Event()

        def pause(seconds):
            retried.set()
            release.set()
            time.sleep(seconds)

        with closing(sqlite3.connect(path)) as conn:
            with wal_write_holder(path, release):
                with mock.patch.object(store_layout, '_pause', pause, create=True):
                    store_layout._configure(conn)
            self.assertTrue(retried.is_set())
            self.assertEqual(database_value(conn, 'PRAGMA journal_mode'), 'wal')
            self.assertEqual(database_value(conn, 'PRAGMA busy_timeout'), 5000)

    def test_configure_budget_covers_sqlites_wait(self):
        for mode in ('reader', 'write holder'):
            with self.subTest(mode=mode):
                path = self.new_rollback_db(f'wal-budget-{mode}.sqlite3')
                state = {}

                def configure():
                    with closing(sqlite3.connect(path)) as conn:
                        started = time.monotonic()
                        state['outcome'] = outcome(lambda: store_layout._configure(conn))
                        state['elapsed'] = time.monotonic() - started
                        state['timeout'] = database_value(conn, 'PRAGMA busy_timeout')

                with closing(sqlite3.connect(path)) as other:
                    other.execute('BEGIN' if mode == 'reader' else 'BEGIN IMMEDIATE').close()
                    if mode == 'reader':
                        with closing(other.execute('SELECT * FROM seed')) as cursor:
                            cursor.fetchall()
                    with mock.patch.object(store_layout, '_WAL_SWITCH_BUDGET_S', 0.3, create=True):
                        worker = threading.Thread(target=configure)
                        worker.start()
                        try:
                            worker.join(timeout=2)
                            alive_at_bound = worker.is_alive()
                        finally:
                            other.commit()
                            worker.join(timeout=8)
                        self.assertFalse(worker.is_alive(), 'worker did not finish after release')
                    self.assertFalse(alive_at_bound, 'WAL switch exceeded its busy-wait budget')
                    self.assertIsInstance(state['outcome'], sqlite3.OperationalError)
                    self.assertEqual(state['outcome'].sqlite_errorname, 'SQLITE_BUSY')
                    self.assertGreaterEqual(state['elapsed'], 0.3)
                    self.assertLess(state['elapsed'], 1.5)
                    self.assertEqual(database_value(other, 'PRAGMA journal_mode'), 'delete')
                    self.assertEqual(state['timeout'], 5000)

    def test_two_finishes_wait_out_a_held_switch(self):
        self.fixture(self.root)
        database = store_layout.ledger_path(self.root, P).resolve()
        barrier = threading.Barrier(2, timeout=10)
        setup = threading.Lock()
        release = threading.Event()
        retried = threading.Event()
        targeted = threading.local()
        first = False
        configure = store_layout._configure

        class ConcurrentTurns:
            def __init__(inner_self):
                inner_self.inner = store_steps.DirectTurns(self.root)

            def run(inner_self, declared, body, *, fence_project=None):
                if declared.ledgers:
                    barrier.wait()
                return inner_self.inner.run(declared, body, fence_project=fence_project)

        def pause(seconds):
            if getattr(targeted, 'first', False):
                retried.set()
                release.set()
            time.sleep(seconds)

        def configure_ledger(conn):
            nonlocal first
            with closing(conn.execute('PRAGMA database_list')) as cursor:
                main = next(filename for _, name, filename in cursor if name == 'main')
            if Path(main).resolve() == database:
                # The peer cannot enter the switch until DDL setup and the
                # write holder are in place for the targeted ledger worker.
                with setup:
                    run_with_holder = not first
                    first = True
                    if run_with_holder:
                        self.assertEqual(database_value(conn, 'PRAGMA journal_mode'), 'delete')
                        holder = wal_write_holder(database, release)
                        holder.__enter__()
                if run_with_holder:
                    targeted.first = True
                    try:
                        return configure(conn)
                    finally:
                        targeted.first = False
                        holder.__exit__(None, None, None)
            return configure(conn)

        results = [None, None]

        def finish(index):
            results[index] = outcome(lambda: finish_creation(ConcurrentTurns(), P))

        threads = [threading.Thread(target=finish, args=(i,)) for i in range(2)]
        with mock.patch.object(store_layout, '_pause', pause, create=True):
            with mock.patch.object(store_layout, '_configure', configure_ledger):
                for thread in threads:
                    thread.start()
                try:
                    for thread in threads:
                        thread.join(timeout=30)
                finally:
                    release.set()
                    for thread in threads:
                        thread.join(timeout=12)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(results, [None, None])
        self.assertEqual(self.rows(self.root, ledger=True), [(P, 'example', 1000)])
        self.assertEqual(self.rows(self.root)[0][2], 'active')
        self.assertTrue(first)
        self.assertTrue(retried.is_set())

    def test_configure_raises_other_errors_at_once(self):
        error = sqlite3.OperationalError('disk I/O error')
        error.sqlite_errorname = 'SQLITE_IOERR'

        class Stub:
            in_transaction = False
            timeout = 5000
            wal_calls = 0

            def execute(self, sql):
                if sql == 'PRAGMA journal_mode=WAL':
                    self.wal_calls += 1
                    raise error
                if sql.startswith('PRAGMA busy_timeout='):
                    self.timeout = int(sql.partition('=')[2])
                elif sql != 'PRAGMA busy_timeout':
                    raise AssertionError(f'unexpected statement: {sql}')
                cursor = mock.Mock()
                cursor.fetchone.return_value = (self.timeout,)
                return cursor

        conn = Stub()
        with mock.patch.object(store_layout, '_WAL_SWITCH_BUDGET_S', 0.03, create=True):
            with self.assertRaises(sqlite3.OperationalError) as raised:
                store_layout._configure(conn)
        self.assertIs(raised.exception, error)
        self.assertEqual(conn.wal_calls, 1)

    def test_finish_twice_concurrently(self):
        # C1: both callers pass admission, so duplicate insertion is observed.
        self.fixture(self.root)
        barrier = threading.Barrier(2, timeout=10)

        class ConcurrentTurns:
            def __init__(self, root):
                self.inner = store_steps.DirectTurns(root)

            def run(self, declared, body, *, fence_project=None):
                if declared.ledgers:
                    barrier.wait()
                return self.inner.run(declared, body, fence_project=fence_project)

        values = [None, None]
        def finish(index):
            values[index] = outcome(lambda: finish_creation(ConcurrentTurns(self.root), P))
        threads = [threading.Thread(target=finish, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(self.rows(self.root, ledger=True), [(P, 'example', 1000)])
        self.assertEqual(self.rows(self.root)[0][2], 'active')
        self.assertEqual(values, [None, None])
