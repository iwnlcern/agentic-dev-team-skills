"""Manifest, quiet and copy boundaries on synthetic 2.9.7 roots."""
from collections.abc import Sequence
from contextlib import closing, contextmanager, ExitStack
import hashlib
import importlib
import io
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import unquote, urlsplit
import uuid

from relay_engine import (
    approval_seal, approvals, jcs, store_backup, store_import, store_layout, store_steps,
)
from relay_engine.tests import records_seal


NOW_MS = 1_790_000_000_000
PROJECT = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
PRIOR_JOB = '019a7850-0000-7000-8000-000000000001'
PRIOR_STORE = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
ROOT_ID = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
ELIGIBILITY_REFUSALS = (
    ValueError, store_layout.NameTaken, store_layout.ReservationChanged, store_layout.HoldConflict,
)


class InterruptedCopy(Exception):
    """A fixture interruption at a copy boundary."""


class QuietClock:
    def __init__(self, during_sleep=None):
        self.elapsed = 0.0
        self.sleeps = []
        self.during_sleep = during_sleep

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.elapsed += seconds
        if self.during_sleep is not None:
            self.during_sleep()


def source_snapshot(root):
    entries = {}
    for path in sorted(root.rglob('*')):
        if path.is_symlink():
            entries[str(path.relative_to(root))] = ('link', os.readlink(path))
        elif path.is_file():
            stat = path.stat()
            entries[str(path.relative_to(root))] = (
                stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, path.read_bytes(),
            )
    return entries


@contextmanager
def offline_cutover_fixture():
    """Suspend an ambient test service while offline cutover installs its own."""
    binding = records_seal._owner
    if binding is None or binding.install is None:
        yield
        return
    service = approval_seal._installed()
    binding.stop()
    try:
        yield
    finally:
        scope = approval_seal.install(service)
        scope.__enter__()
        binding.install = scope


def run_cutover(migrate, root, turns, job, stamp):
    with offline_cutover_fixture():
        return migrate.cutover(root, turns, job, stamp, seal_root=root.parent / 'seal')


class StoreMigrationCopyTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name).resolve()
        records_seal._binding(self)

    def producer(self, first_api):
        module = 'relay_engine.store_migrate'
        try:
            return importlib.import_module(module)
        except ModuleNotFoundError as error:
            if error.name != module:
                raise
        self.fail(f'reached {first_api}: missing producer {module}')

    def fixture(self, label):
        area = self.scratch / label
        area.mkdir(mode=0o700)
        root = area / 'store'
        with closing(store_layout.open_catalogue(root)):
            pass
        legacy = area / 'legacy'
        legacy.mkdir(mode=0o700)
        engine = legacy / '.engine'
        engine.mkdir(mode=0o700)
        seed = area / 'seed.sqlite3'
        with closing(sqlite3.connect(seed)) as conn, conn:
            conn.execute('CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)').close()
            conn.executemany('INSERT INTO meta VALUES (?, ?)', (
                ('schema_version', '1'), ('canonical_root', str(legacy)),
                ('root_uuid', ROOT_ID), ('run_id', 'fixture'),
            )).close()
        (engine / 'ledger.db').write_bytes(seed.read_bytes())
        (engine / 'ledger.db-wal').write_bytes(b'')
        (engine / 'ledger.db-shm').write_bytes(b'')
        (legacy / 'relays').mkdir(mode=0o700)
        (legacy / 'relays' / 'notice.md').write_bytes(b'Fixture final notice\n')
        snapshot = source_snapshot(legacy)
        self.assertEqual(set(snapshot), {
            '.engine/ledger.db', '.engine/ledger.db-wal',
            '.engine/ledger.db-shm', 'relays/notice.md',
        })
        self.assertTrue(snapshot['.engine/ledger.db'][-1].startswith(b'SQLite format 3\x00'))
        self.assertEqual(snapshot['relays/notice.md'][-1], b'Fixture final notice\n')
        turns = store_steps.DirectTurns(root)
        self.assertTrue(self.store_id(turns))
        return root, turns, legacy

    def store_id(self, turns):
        def read(conns):
            with closing(conns['catalogue'].execute('SELECT store_id FROM catalogue_identity')) as rows:
                return rows.fetchone()[0]
        return turns.run(store_steps.Declared('read', {}), read)

    def start(self, migrate, root, turns, legacy, *, mode='new-project', name='fixture', roots=None):
        paths = (legacy,) if roots is None else roots
        return migrate.start(root, turns, migrate.MigrationManifest(mode, name, paths), NOW_MS)

    def quiet(self, migrate, root, turns, job_id, *, clock=None, status=None):
        clock = QuietClock() if clock is None else clock
        status = (lambda _root: False) if status is None else status
        with mock.patch.object(time, 'monotonic', clock.monotonic), mock.patch.object(
                time, 'sleep', clock.sleep):
            return migrate.quiet(root, turns, job_id, status)

    def job_path(self, root, job_id):
        self.assertEqual(uuid.UUID(job_id).version, 7)
        path = root / 'migrations' / job_id
        self.assertTrue((path / 'job.sqlite3').is_file())
        return path

    def checkpoint(self, root, job_id):
        with closing(store_steps.open_journal(self.job_path(root, job_id))) as journal:
            return journal.last_checkpoint()

    def seed_reservation(self, root, turns, *, case, project=PROJECT):
        job_id = None if case == 'base creation' else PRIOR_JOB
        if job_id is not None:
            store_id = PRIOR_STORE if case == 'orphaned' else self.store_id(turns)
            with closing(store_steps.open_journal(
                    store_steps.migration_dir(root, job_id), create=True)) as journal:
                journal.checkpoint('manifest', {
                    'job_id': job_id, 'store_id': store_id, 'project_id': project,
                    'project_name': 'reserved', 'mode': 'new-project', 'roots': [],
                })
                if case in ('undone', 'held', 'ledger', 'other name', 'held name'):
                    journal.checkpoint('undo', {'project_id': project})

        def write(conns):
            conn = conns['catalogue']
            store_layout.reserve_project(conn, project, 'reserved', NOW_MS, held_by_job=job_id)
            if case == 'active':
                store_layout.activate_project(conn, project)
            if case == 'held':
                store_layout.take_holds(conn, PRIOR_JOB, 'undo', (store_layout.project_scope(project),), NOW_MS)
        turns.run(store_steps.Declared('written', {}), write)
        if case == 'ledger':
            with closing(store_layout.open_ledger(root, project, create=True)) as conn:
                conn.execute(
                    'INSERT INTO projects(id,name,created_at) VALUES (?,?,?)',
                    (project, 'reserved', NOW_MS),
                ).close()
                conn.commit()

    def test_manifest_modes(self):
        root, turns, legacy = self.fixture('new-project')
        migrate = self.producer('start')
        job_id = self.start(migrate, root, turns, legacy)
        phase, manifest = self.checkpoint(root, job_id)
        self.assertEqual(phase, 'manifest')
        self.assertEqual(manifest['store_id'], self.store_id(turns))
        encoded = repr(manifest)
        for identity in (str(legacy), ROOT_ID, 'fixture'):
            self.assertIn(identity, encoded)

        for case in ('undone', 'orphaned', 'active', 'base creation', 'other name',
                     'in progress', 'held', 'ledger', 'held name'):
            with self.subTest(case=case):
                root, turns, legacy = self.fixture(case)
                self.seed_reservation(root, turns, case=case)
                mode = 'new-project' if case == 'held name' else 'takeover'
                name = 'unreserved' if case == 'other name' else 'reserved'
                if case in ('undone', 'orphaned'):
                    job_id = self.start(migrate, root, turns, legacy, mode=mode, name=name)
                    phase, manifest = self.checkpoint(root, job_id)
                    self.assertEqual(phase, 'manifest')
                    self.assertEqual(manifest['project_id'], PROJECT)
                    self.assertEqual(manifest['project_name'], 'reserved')
                else:
                    with self.assertRaises(ELIGIBILITY_REFUSALS):
                        self.start(migrate, root, turns, legacy, mode=mode, name=name)

        root, turns, legacy = self.fixture('duplicate')
        with self.assertRaises(ELIGIBILITY_REFUSALS):
            self.start(migrate, root, turns, legacy, roots=(legacy, legacy))
        root, turns, legacy = self.fixture('already moved')
        engine = legacy / '.engine'
        (engine / 'seats').mkdir(mode=0o700)
        (engine / 'drafts').mkdir(mode=0o700)
        original = engine.rename(legacy / '.engine.migrated-to-v3')
        engine.mkdir(mode=0o700)
        seats = engine / 'seats'
        seats.mkdir(mode=0o700)
        drafts = engine / 'drafts'
        drafts.mkdir(mode=0o700)
        # The original seats and drafts are empty in this synthetic root.
        self.assertEqual(list((original / 'seats').iterdir()), [])
        self.assertEqual(list((original / 'drafts').iterdir()), [])
        self.assertTrue((original / 'ledger.db').is_file())
        marker = engine / 'daemon.json'
        marker.write_bytes(
            b'{"state": "ready", "socket": "/nonexistent/adt-v3-moved/s", '
            b'"identity": {"kit": "3.0.0", "fp": "'
            + b'0' * 64
            + b'", "install": "/MOVED TO KIT 3.0.0 - this root is served by the global '
            b'v3 engine; finish or restart this session on kit 3.0.0"}, '
            b'"nonce": "00000000-0000-0000-0000-000000000000", "pid_start_time": "0"}\n'
        )
        self.addCleanup(seats.chmod, 0o700)
        self.addCleanup(engine.chmod, 0o700)
        marker.chmod(0o400)
        seats.chmod(0o500)
        engine.chmod(0o500)
        self.assertEqual(hashlib.sha256(marker.read_bytes()).hexdigest(),
                         '4a9c34859cf78db4a00dfcdbf152dc08650613784507b1b9eea6a9fc024632f0')
        self.assertEqual(tuple(p.stat().st_mode & 0o777 for p in (engine, seats, drafts, marker)),
                         (0o500, 0o500, 0o700, 0o400))
        self.assertFalse((engine / 'ledger.db').exists())
        with self.assertRaises(ELIGIBILITY_REFUSALS) as refusal:
            self.start(migrate, root, turns, legacy)
        self.assertIn('moved-layout marker', str(refusal.exception))

    @contextmanager
    def observe_opens(self, inspect_before, inspect_after=lambda _fd, _name, _dir_fd: None):
        os_open, io_open = os.open, io.open

        def open_fd(name, *args, **kwargs):
            inspect_before(name, kwargs.get('dir_fd'))
            fd = os_open(name, *args, **kwargs)
            try:
                inspect_after(fd, name, kwargs.get('dir_fd'))
            except BaseException:
                os.close(fd)
                raise
            return fd

        def open_file(name, *args, **kwargs):
            inspect_before(name, None)
            handle = io_open(name, *args, **kwargs)
            try:
                inspect_after(handle.fileno(), name, None)
            except BaseException:
                handle.close()
                raise
            return handle

        with mock.patch.object(os, 'open', open_fd), mock.patch.object(io, 'open', open_file), \
                mock.patch('builtins.open', open_file):
            yield

    def names_entry(self, name, dir_fd, entry):
        if isinstance(name, int):
            return False
        name = Path(os.fsdecode(name))
        if dir_fd is None or name.is_absolute():
            return name == entry
        return name == Path(entry.name) and os.path.samestat(os.fstat(dir_fd), entry.parent.stat())

    def test_not_quiet_refuses(self):
        root, turns, legacy = self.fixture('wal-changes')
        wal = legacy / '.engine' / 'ledger.db-wal'
        self.assertEqual(wal.read_bytes(), b'')
        migrate = self.producer('quiet')
        job_id = self.start(migrate, root, turns, legacy)
        before = self.checkpoint(root, job_id)
        self.assertEqual(before[0], 'manifest')
        seen_at = []
        status_paths = []
        open_wal = io.open

        def change_wal():
            with open_wal(wal, 'wb') as stream:
                stream.write(b'changed during quiet')

        clock = QuietClock(change_wal)

        def observe(name, dir_fd):
            if self.names_entry(name, dir_fd, wal):
                seen_at.append(clock.monotonic())

        def status(path):
            status_paths.append(Path(path))
            return False

        with self.observe_opens(observe), self.assertRaises(migrate.NotQuiet) as error:
            self.quiet(migrate, root, turns, job_id, clock=clock, status=status)
        self.assertIn('ledger.db-wal', str(error.exception))
        self.assertEqual(set(status_paths), {legacy})
        self.assertEqual(sorted(set(seen_at)), [0.0, 60.0])
        self.assertEqual(sum(clock.sleeps), 60.0)
        self.assertEqual(self.checkpoint(root, job_id), before)

    def copied_files(self, root, job_id, wanted):
        source = self.job_path(root, job_id) / 'source'
        (ledger,) = source.glob('*/ledger.db')
        return {name: ledger.with_name(name) for name in wanted}

    def test_committed_copy_reader(self):
        import json
        import shutil
        import stat

        from relay_engine import store_import
        from relay_engine.tests.test_store_import import LEGACY_DDL

        migrate = self.producer('copy')
        rendered_path = 'fixture/r1.md'
        original_mtime = 1793525400000000000
        headers = {'FROM': 'fixture.planner', 'TO': '', 'CC': ''}
        document = b'# synthetic\n\nPHASE: SITREP\nFROM: fixture.planner\nTO: \nCC: \n\nfixture\n'

        def inventory(directory):
            entries = {}
            for entry in (directory, *sorted(directory.rglob('*'))):
                metadata = entry.lstat()
                data = entry.read_bytes() if stat.S_ISREG(metadata.st_mode) else None
                entries[entry.relative_to(directory).as_posix()] = (
                    metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mode,
                    metadata.st_mtime_ns, data,
                )
            return entries

        def make(label, *, literal=rendered_path, write_render=True, mtime=original_mtime,
                 rendered=document):
            root, turns, legacy = self.fixture(label)
            seed = legacy.parent / 'legacy-seed.sqlite3'
            with closing(sqlite3.connect(seed)) as conn, conn:
                conn.executescript(LEGACY_DDL).close()
                conn.executemany('INSERT INTO meta VALUES (?, ?)', (
                    ('schema_version', '1'), ('canonical_root', str(legacy)),
                    ('root_uuid', ROOT_ID), ('run_id', 'fixture'),
                )).close()
                conn.execute(
                    'INSERT INTO relays (seq,stamp,rendered_path,phase,role,dispatch_id,'
                    'run_id,from_seat,to_seats,cc_seats,subject,headers_json,body,'
                    'body_sha256,content_hash,origin) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (1, '20261101-013000', literal, 'SITREP', 'Pair Planner', 'fixture-1',
                     'fixture', 'fixture.planner', '[]', '[]', 'Synthetic source',
                     json.dumps(headers), document, hashlib.sha256(document).hexdigest(),
                     '0' * 64, 'hand'),
                ).close()
            engine = legacy / '.engine'
            (engine / 'ledger.db').write_bytes(seed.read_bytes())
            self.assertTrue((engine / 'ledger.db-wal').is_file())
            self.assertTrue((engine / 'ledger.db-shm').is_file())
            render = legacy / rendered_path
            if write_render:
                self.assertEqual(literal, rendered_path)
                render.parent.mkdir()
                render.write_bytes(rendered)
                os.utime(render, ns=(mtime, mtime))
                self.assertEqual(render.stat().st_mtime_ns, mtime)
            return root, turns, legacy, render, self.start(migrate, root, turns, legacy)

        def job_paths(root, job_id):
            job = self.job_path(root, job_id)
            return job, job / 'source' / '0'

        @contextmanager
        def private_sqlite(legacy, job):
            connect = sqlite3.connect
            duplicates = []
            ordinary = []

            def guarded(database, *args, **kwargs):
                value = os.fsdecode(database)
                path = Path(unquote(urlsplit(value).path) if value.startswith('file:') else value)
                resolved = path.resolve()
                self.assertFalse(resolved.is_relative_to(legacy), resolved)
                if resolved.name == 'ledger.db':
                    self.assertFalse(resolved.is_relative_to(job), resolved)
                    duplicates.append(resolved.parent)
                else:
                    ordinary.append(resolved)
                return connect(database, *args, **kwargs)

            with mock.patch.object(sqlite3, 'connect', guarded):
                yield duplicates, ordinary
            self.assertTrue(all(not path.exists() for path in duplicates))

        def root_read_guard(legacy):
            original_dirs = {(item.stat().st_dev, item.stat().st_ino)
                             for item in (legacy, *legacy.rglob('*')) if item.is_dir()}

            def guard(name, descriptor):
                if isinstance(name, int):
                    return
                candidate = Path(os.fsdecode(name))
                if candidate.is_absolute():
                    self.assertFalse(candidate.is_relative_to(legacy), candidate)
                elif descriptor is not None:
                    metadata = os.fstat(descriptor)
                    self.assertNotIn((metadata.st_dev, metadata.st_ino), original_dirs, candidate)
            return self.observe_opens(guard)

        def checked_read(root, turns, legacy, job_id):
            job, _ = job_paths(root, job_id)
            with private_sqlite(legacy, job) as (duplicates, ordinary), root_read_guard(legacy):
                roots = migrate.read_copied_sources(root, turns, job_id)
            self.assertTrue(duplicates)
            self.assertTrue(ordinary)
            (source,) = roots
            self.assertEqual((source.root_uuid, source.run_id), (ROOT_ID, 'fixture'))
            return roots

        def quiet_copy(root, turns, legacy, job_id):
            self.quiet(migrate, root, turns, job_id)
            job, _ = job_paths(root, job_id)
            with private_sqlite(legacy, job):
                migrate.copy(root, turns, job_id)
            self.assertEqual(self.checkpoint(root, job_id)[0], 'copy')

        def assert_plan(roots):
            plan = store_import.plan_relays(roots)
            self.assertEqual(plan.listed, (
                store_import.Listed('offset resolved by file mtime', rendered_path, False),
            ))
            self.assertEqual(plan.refused, 0)
            (relay,) = plan.relays
            self.assertEqual(relay.header_bytes + relay.body, document)
            self.assertEqual(relay.created_at, original_mtime // 1_000_000)
            self.assertEqual(roots[0].relays[0]['rendered_bytes'], document)
            return plan

        def assert_refused(roots, literal):
            plan = store_import.plan_relays(roots)
            self.assertEqual(plan.relays, ())
            self.assertEqual(plan.refused, 1)
            self.assertIn(store_import.Listed('source bytes differ', literal), plan.listed)

        def invalid(root, turns, legacy, job_id, reason):
            job, _ = job_paths(root, job_id)
            phase = self.checkpoint(root, job_id)
            retained = inventory(job / 'source')
            before_source = inventory(legacy)
            with (private_sqlite(legacy, job), root_read_guard(legacy),
                  self.assertRaises(ValueError) as failure):
                migrate.read_copied_sources(root, turns, job_id)
            self.assertEqual(failure.exception.reason, reason)
            self.assertIn(job_id, str(failure.exception))
            self.assertIn('0', str(failure.exception))
            self.assertEqual(self.checkpoint(root, job_id), phase)
            self.assertEqual(inventory(job / 'source'), retained)
            self.assertEqual(inventory(legacy), before_source)

        root, turns, legacy, render, job_id = make('reader-repeated-hour')
        original = inventory(legacy)
        quiet_copy(root, turns, legacy, job_id)
        self.assertEqual(inventory(legacy), original)
        self.assertTrue(callable(getattr(migrate, 'read_copied_sources', None)),
                        'missing store_migrate.read_copied_sources')

        with self.subTest(case='repeated-hour-replay'):
            job, copy_root = job_paths(root, job_id)
            self.assertTrue((copy_root / 'ledger.db').is_file())
            self.assertTrue((copy_root / 'ledger.db-wal').is_file())
            self.assertTrue((copy_root / 'ledger.db-shm').is_file())
            checkpoint = self.checkpoint(root, job_id)
            first = assert_plan(checked_read(root, turns, legacy, job_id))
            copied = copy_root / 'rendered' / rendered_path
            os.utime(copied, ns=(original_mtime + 3_600_000_000_000,) * 2)
            retained = inventory(job / 'source')
            second = assert_plan(checked_read(root, store_steps.DirectTurns(root), legacy, job_id))
            self.assertEqual(first, second)
            self.assertEqual(inventory(legacy), original)
            self.assertEqual(inventory(job / 'source'), retained)
            self.assertEqual(self.checkpoint(root, job_id), checkpoint)
            print('copy-reader case: repeated-hour-replay')

        with self.subTest(case='integer-second-boundary'):
            r, t, l, _, j = make('reader-second-boundary', mtime=original_mtime + 999_999_999)
            quiet_copy(r, t, l, j)
            assert_plan(checked_read(r, t, l, j))
            print('copy-reader case: integer-second-boundary')

        for label, literal in (('missing-at-quiet', rendered_path),
                               ('unsafe-ledger-spelling', '../outside.md')):
            with self.subTest(case=label):
                r, t, l, _, j = make(label, literal=literal, write_render=False)
                before = inventory(l)

                def no_unsafe_open(name, _dir_fd):
                    if not isinstance(name, int):
                        self.assertNotIn('outside.md', os.fsdecode(name))

                with self.observe_opens(no_unsafe_open):
                    quiet_copy(r, t, l, j)
                roots = checked_read(r, t, l, j)
                self.assertEqual(len(roots[0].relays), 1)
                (row,) = roots[0].relays
                self.assertEqual((row['seq'], row['rendered_path']), (1, literal))
                self.assertIsNone(row['rendered_bytes'])
                self.assertIsNone(row['file_mtime'])
                self.assertTrue(row['file_error'])
                assert_refused(roots, literal)
                self.assertEqual(inventory(l), before)
                print(f'copy-reader case: {label}')

        for label in ('selected-path-drift', 'selected-mtime-drift-during-quiet',
                      'selected-mtime-drift-after-quiet'):
            with self.subTest(case=label):
                r, t, l, path, j = make(label)
                if label == 'selected-mtime-drift-during-quiet':
                    self.quiet(migrate, r, t, j, clock=QuietClock(
                        lambda: os.utime(path, ns=(original_mtime + 1000,) * 2)))
                else:
                    self.quiet(migrate, r, t, j)
                    if label == 'selected-path-drift':
                        path.unlink()
                    else:
                        os.utime(path, ns=(original_mtime + 1000,) * 2)
                before = inventory(l)
                checkpoint = self.checkpoint(r, j)
                with self.assertRaises(migrate.NotQuiet) as failure:
                    migrate.copy(r, t, j)
                self.assertIn(rendered_path, str(failure.exception))
                self.assertEqual(self.checkpoint(r, j), checkpoint)
                self.assertFalse((self.job_path(r, j) / 'source').exists())
                self.assertEqual(inventory(l), before)
                print(f'copy-reader case: {label}')

        for label in ('committed-render-byte-damage', 'committed-render-absent',
                      'committed-receipt-damage', 'committed-receipt-missing-row'):
            with self.subTest(case=label):
                selected = label != 'committed-receipt-missing-row'
                r, t, l, _, j = make(label, write_render=selected)
                quiet_copy(r, t, l, j)
                job, copy_root = job_paths(r, j)
                copied = copy_root / 'rendered' / rendered_path
                receipt = copy_root / 'rendered-receipt.json'
                if label == 'committed-render-byte-damage':
                    data = copied.read_bytes()
                    copied.write_bytes(bytes((data[0] ^ 1,)) + data[1:])
                elif label == 'committed-render-absent':
                    copied.unlink()
                elif label == 'committed-receipt-damage':
                    receipt.write_bytes(receipt.read_bytes() + b'!')
                else:
                    record = json.loads(receipt.read_bytes())
                    self.assertEqual(len(record['defects']), 1)
                    record['defects'] = []
                    raw = json.dumps(record, sort_keys=True, separators=(',', ':')).encode() + b'\n'
                    receipt.write_bytes(raw)
                    _, data = self.checkpoint(r, j)
                    data['rendered_receipts'][0] = hashlib.sha256(raw).hexdigest()
                    with closing(store_steps.open_journal(job)) as journal:
                        journal.checkpoint('copy', data)
                invalid(r, t, l, j, 'copy-input-invalid')
                print(f'copy-reader case: {label}')

        with self.subTest(case='legacy-copy-checkpoint'):
            r, t, l, _, j = make('legacy-copy-checkpoint')
            self.quiet(migrate, r, t, j)
            _, data = self.checkpoint(r, j)
            data.pop('fingerprint_mtimes', None)
            job, copy_root = job_paths(r, j)
            copy_root.mkdir(parents=True)
            for name in ('ledger.db', 'ledger.db-wal', 'ledger.db-shm'):
                shutil.copyfile(l / '.engine' / name, copy_root / name)
            (copy_root / 'manifest.json').write_bytes(
                json.dumps(data['fingerprints'][0], sort_keys=True, separators=(',', ':')).encode() + b'\n')
            with closing(store_steps.open_journal(job)) as journal:
                journal.checkpoint('copy', data)
            invalid(r, t, l, j, 'copy-format-incompatible')
            print('copy-reader case: legacy-copy-checkpoint')

        with self.subTest(case='committed-ledger-document-mismatch'):
            r, t, l, _, j = make('committed-ledger-document-mismatch', rendered=document + b'changed')
            quiet_copy(r, t, l, j)
            assert_refused(checked_read(r, t, l, j), rendered_path)
            print('copy-reader case: committed-ledger-document-mismatch')

    def test_import_staging_rows(self):
        import json

        from relay_engine import store_import
        from relay_engine.tests.test_store_import import LEGACY_DDL

        migrate = self.producer('copy')
        root, turns, legacy_a = self.fixture('prepared-a')
        _, _, legacy_b = self.fixture('prepared-b')
        other_root_id = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd'
        parent_path, reply_path = 'fixture/parent.md', 'fixture/reply.md'
        stamp = '20260801-120000'
        parent = ('parent', parent_path, 'fixture.planner', 'fixture.implementer', b'parent payload\n')
        reply = ('reply', reply_path, 'fixture.implementer', 'fixture.planner', b'reply payload\n')
        expected = {}

        for legacy, source_id, rows, origin in (
                (legacy_a, ROOT_ID, (parent, reply), 'hand'),
                (legacy_b, other_root_id, (parent,), 'adopted')):
            seed = legacy.parent / 'staging-seed.sqlite3'
            with closing(sqlite3.connect(seed)) as db, db:
                db.executescript(LEGACY_DDL).close()
                db.executemany('INSERT INTO meta VALUES (?, ?)', (
                    ('schema_version', '1'), ('canonical_root', str(legacy)),
                    ('root_uuid', source_id), ('run_id', 'fixture'),
                )).close()
                db.execute("INSERT INTO runs VALUES ('fixture', 'operator')").close()
                for number, (name, path, sender, to, body) in enumerate(rows, 1):
                    headers = {'PHASE': 'SITREP', 'FROM': sender, 'TO': to, 'CC': 'operator'}
                    if name == 'reply':
                        headers['IN_REPLY_TO'] = parent_path
                    prefix = (f'# {name}\n\n' + ''.join(f'{k}: {v}\n' for k, v in headers.items()) + '\n').encode()
                    document = prefix + body
                    digest = hashlib.sha256(document).hexdigest()
                    target = legacy / path
                    target.parent.mkdir(exist_ok=True)
                    target.write_bytes(document)
                    db.execute(
                        'INSERT INTO relays (seq,stamp,rendered_path,phase,role,dispatch_id,'
                        'run_id,from_seat,to_seats,cc_seats,subject,headers_json,body,'
                        'body_sha256,content_hash,origin) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (number, stamp, path, 'SITREP',
                         'Pair Planner' if name == 'parent' else 'Pair Implementer',
                         name, 'fixture', sender, json.dumps([to]), '["operator"]',
                         name, json.dumps(headers), document, digest, digest, origin),
                    ).close()
                    expected[source_id, number] = (name, path, origin, headers, prefix, body, digest)
            (legacy / '.engine' / 'ledger.db').write_bytes(seed.read_bytes())

        source_before = {legacy: source_snapshot(legacy) for legacy in (legacy_a, legacy_b)}
        job_id = self.start(migrate, root, turns, legacy_a, roots=(legacy_a, legacy_b))
        self.quiet(migrate, root, turns, job_id)
        migrate.copy(root, turns, job_id)
        phase, copied = self.checkpoint(root, job_id)
        self.assertEqual(phase, 'copy')
        self.assertEqual(len(copied['rendered_receipts']), 2)
        sources = migrate.read_copied_sources(root, turns, job_id)
        self.assertEqual([source.root_uuid for source in sources], [ROOT_ID, other_root_id])
        mapped = store_import.plan_relays(sources)
        self.assertEqual([item.subject for item in mapped.relays], ['parent', 'reply'])
        self.assertEqual([len(item.provenance) for item in mapped.relays], [2, 1])
        self.assertEqual(mapped.relays[1].parent, 0)
        stage = self.job_path(root, job_id) / 'staging' / 'ledger.sqlite3'
        self.assertFalse(stage.parent.exists())

        self.assertTrue(callable(getattr(migrate, 'import_staging', None)),
                        'reached committed copy: missing store_migrate.import_staging')
        report = migrate.import_staging(root, turns, job_id)
        self.assertIsInstance(report, store_import.Report)
        self.assertEqual((report.store_id, report.project_id), (copied['store_id'], copied['project_id']))
        self.assertEqual(self.checkpoint(root, job_id)[0], 'import')
        self.assertTrue(stage.is_file())
        self.assertFalse(Path(str(stage) + '-wal').exists())
        self.assertFalse(Path(str(stage) + '-shm').exists())
        prepared = self.checkpoint(root, job_id)[1]['prepared']
        self.assertEqual((prepared['size'], prepared['sha256']),
                         (stage.stat().st_size, hashlib.sha256(stage.read_bytes()).hexdigest()))

        def rows(db, query):
            with closing(db.execute(query)) as cursor:
                return cursor.fetchall()

        with closing(sqlite3.connect(stage.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            stored = rows(db, 'SELECT id,subject,parent_id,needs,header_bytes,body FROM relays '
                              'JOIN bodies ON bodies.relay_id=relays.id ORDER BY handle')
            parent_id, reply_id = (row[0] for row in stored)
            first = expected[ROOT_ID, 1]
            second = expected[ROOT_ID, 2]
            self.assertEqual(stored, [
                (parent_id, 'parent', None, 'none', len(first[4]), first[5]),
                (reply_id, 'reply', parent_id, 'none', len(second[4]), second[5]),
            ])
            self.assertEqual(rows(db, 'SELECT from_relay_id,target_relay_id,spelling FROM edges'),
                             [(reply_id, parent_id, parent_path)])
            provenance = rows(db, 'SELECT relay_id,root_uuid,seq,rendered_path,origin,headers_json,'
                                  'source_sha256,delivery_marked_at FROM imported_relays ORDER BY root_uuid,seq')
            relay_ids = {'parent': parent_id, 'reply': reply_id}
            marked = copied['marked_at_ms']
            self.assertEqual([(rid, source, seq, path, origin, json.loads(headers), sha, marker)
                              for rid, source, seq, path, origin, headers, sha, marker in provenance],
                             [(relay_ids[name], source, seq, path, origin, headers, sha, marked)
                              for (source, seq), (name, path, origin, headers, _, _, sha)
                              in sorted(expected.items())])
            self.assertEqual(rows(db, 'SELECT r.subject,c.role,s.role,c.special,c.delivered_at,c.opened_at '
                                      'FROM recipients c JOIN relays r ON r.id=c.relay_id '
                                      'LEFT JOIN seats s ON s.id=c.seat_id ORDER BY r.handle,c.role'), [
                ('parent', 'cc', None, 'operator', None, marked),
                ('parent', 'to', 'implementer', None, marked, marked),
                ('reply', 'cc', None, 'operator', None, marked),
                ('reply', 'to', 'planner', None, marked, marked),
            ])
            for table in ('snapshots', 'verification_requests', 'slips', 'slip_events', 'seat_activity'):
                self.assertEqual(rows(db, f'SELECT count(*) FROM {table}'), [(0,)])
            with closing(sqlite3.connect(':memory:')) as control:
                db.backup(control)
                offered = ("SELECT relay_id FROM recipients WHERE role='to' "
                           "AND delivered_at IS NULL AND opened_at IS NULL ORDER BY relay_id")
                self.assertEqual(rows(control, offered), [])
                control.execute('UPDATE recipients SET delivered_at=NULL, opened_at=NULL').close()
                self.assertCountEqual(rows(control, offered), [(parent_id,), (reply_id,)])

        def private_catalogue(conns):
            db = conns['catalogue']
            self.assertEqual(store_layout.route_state(db, copied['project_id']), 'absent')
            self.assertEqual(rows(db, 'SELECT count(*) FROM maintenance_holds'), [(0,)])

        turns.run(store_steps.Declared('read', {}), private_catalogue)
        self.assertEqual({legacy: source_snapshot(legacy) for legacy in (legacy_a, legacy_b)}, source_before)

    def _copied_import_fixture(self, label, rows, *, cutover=False, takeover_project=None,
                               paired=False, third=False, marker_folders=('seats', 'drafts')):
        import json

        from relay_engine.tests.test_store_import import LEGACY_DDL

        migrate = self.producer('copy')
        root, turns, legacy = self.fixture(label)
        seed = legacy.parent / 'import-controls.sqlite3'
        with closing(sqlite3.connect(seed)) as db, db:
            db.executescript(LEGACY_DDL).close()
            db.executemany('INSERT INTO meta VALUES (?, ?)', (
                ('schema_version', '1'), ('canonical_root', str(legacy)),
                ('root_uuid', ROOT_ID), ('run_id', 'fixture'),
            )).close()
            db.execute("INSERT INTO runs VALUES ('fixture', 'operator')").close()
            for seq, (name, sender, to, cc, references) in enumerate(rows, 1):
                path = f'relays/{name}.md'
                headers = {'PHASE': 'SITREP', 'FROM': sender, 'TO': to}
                if cc:
                    headers['CC'] = ', '.join(cc)
                if references:
                    headers['IN_REPLY_TO'] = ', '.join(f'relays/{ref}.md' for ref in references)
                fields = ''.join(f'{key}: {value}\n' for key, value in headers.items())
                document = f'# {name}\n\n{fields}\n{name} payload\n'.encode()
                digest = hashlib.sha256(document).hexdigest()
                (legacy / path).write_bytes(document)
                db.execute(
                    'INSERT INTO relays (seq,stamp,rendered_path,phase,role,dispatch_id,'
                    'run_id,from_seat,to_seats,cc_seats,subject,headers_json,body,'
                    'body_sha256,content_hash,origin) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (seq, '20260801-120000', path, 'SITREP',
                     'Pair Planner' if sender == 'fixture.planner' else 'Pair Implementer',
                     name, 'fixture', sender, json.dumps([to]), json.dumps(cc), name,
                     json.dumps(headers), document, digest, digest, 'hand'),
                ).close()
        (legacy / '.engine' / 'ledger.db').write_bytes(seed.read_bytes())

        if cutover:
            for folder in marker_folders:
                directory = legacy / '.engine' / folder
                directory.mkdir(mode=0o700)
                if len(marker_folders) == 1:
                    seat = directory / 'fixture.implementer'
                    seat.mkdir(mode=0o700)
                    (seat / 'fixture.txt').write_bytes(b'retained marker payload')
        roots = (legacy,)
        for label in (('second-root', 'third-root') if third else ('second-root',) if paired else ()):
            extra = legacy.with_name(label)
            shutil.copytree(legacy, extra)
            with closing(sqlite3.connect(extra / '.engine' / 'ledger.db')) as db, db:
                db.executemany('UPDATE meta SET value=? WHERE key=?', (
                    (str(extra), 'canonical_root'), (str(uuid.uuid4()), 'root_uuid'),
                )).close()
            roots += (extra,)
        if takeover_project is None:
            job_id = self.start(migrate, root, turns, legacy, roots=roots)
        else:
            self.seed_reservation(root, turns, case='undone', project=takeover_project)
            job_id = self.start(migrate, root, turns, legacy, mode='takeover', name='reserved')
        self.quiet(migrate, root, turns, job_id)
        migrate.copy(root, turns, job_id)
        self.assertEqual(self.checkpoint(root, job_id)[0], 'copy')
        return migrate, root, turns, legacy, job_id

    def test_staging_mints_one_first_chain(self):
        migrate, root, turns, _, job_id = self._copied_import_fixture('first-chain', (
            ('first', 'fixture.planner', 'fixture.implementer', ('operator',), ()),
        ))
        migrate.import_staging(root, turns, job_id)
        phase, data = self.checkpoint(root, job_id)
        self.assertEqual(phase, 'import')
        ledger = self.job_path(root, job_id) / 'staging' / 'ledger.sqlite3'

        def chains():
            with closing(sqlite3.connect(ledger.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
                with closing(db.execute(
                    'SELECT project_id, chain_id, predecessor_chain_id, predecessor_m, settle_job_id'
                    ' FROM approval_chains'
                )) as cursor:
                    return cursor.fetchall()

        rows = chains()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0], (data['project_id'], data['first_chain'], None, None, None))
        expected_digest = hashlib.sha256(ledger.read_bytes()).hexdigest()
        self.assertEqual(data['prepared']['sha256'], expected_digest)
        migrate.import_staging(root, turns, job_id)
        self.assertEqual(chains(), rows)
        self.assertEqual(self.checkpoint(root, job_id), (phase, data))

    def _assert_copy_retained_for_import(self, root, job_id, copied):
        attempt = {key: copied[key] for key in (
            'job_id', 'store_id', 'project_id', 'project_name', 'marked_at_ms',
            'rendered_receipts',
        )}
        attempt['decisions'] = copied.get('decisions', {})
        self.assertEqual(self.checkpoint(root, job_id),
                         ('copy', {**copied, 'import_attempt': attempt}))
        self.assertFalse((self.job_path(root, job_id) / 'staging').exists())
        return attempt

    def test_import_answers_rows(self):
        from relay_engine import imports

        planner, implementer = 'fixture.planner', 'fixture.implementer'
        rows = (
            ('parent', planner, implementer, ('operator',), ()),
            ('answered', planner, 'operator', (implementer,), ()),
            ('unrelated', planner, implementer, ('operator',), ()),
            ('first', implementer, planner, ('operator',), ('parent', 'answered')),
            ('second', implementer, planner, ('operator',), ('parent', 'answered')),
        )
        migrate, root, turns, _, job_id = self._copied_import_fixture('answers', rows)
        _, copied = self.checkpoint(root, job_id)
        marked = copied['marked_at_ms']
        ledger = self.job_path(root, job_id) / 'staging' / 'ledger.sqlite3'
        write_relay = imports.import_relay_step
        ids = {}

        def observe(conn, project_id, relay, *, marked_at_ms):
            if relay.subject in ('first', 'second'):
                self.assertEqual(relay.parent_id, ids['parent'])
                self.assertEqual(relay.answers, (ids['answered'],))
            relay_id = write_relay(conn, project_id, relay, marked_at_ms=marked_at_ms)
            ids[relay.subject] = relay_id
            return relay_id

        with mock.patch.object(imports, 'import_relay_step', side_effect=observe):
            report = migrate.import_staging(root, turns, job_id)
        self.assertEqual(report.unresolved(), ['team needs finished-or-running choice: fixture'])
        self.assertEqual(report.answers_listed(), [])
        self.assertEqual(self.checkpoint(root, job_id)[0], 'import')
        with closing(sqlite3.connect(ledger.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            with closing(db.execute('SELECT id,subject,parent_id FROM relays ORDER BY handle')) as cursor:
                self.assertEqual(cursor.fetchall(), [
                    (ids[name], name, ids['parent'] if name in ('first', 'second') else None)
                    for name, *_ in rows
                ])
            with closing(db.execute(
                    'SELECT r.subject,c.role,s.role,c.special,c.delivered_at,c.opened_at,c.answered_by '
                    'FROM recipients c JOIN relays r ON r.id=c.relay_id '
                    'LEFT JOIN seats s ON s.id=c.seat_id '
                    "WHERE r.subject IN ('parent','answered','unrelated') ORDER BY r.handle,c.role"
            )) as cursor:
                self.assertEqual(cursor.fetchall(), [
                    ('parent', 'cc', None, 'operator', None, marked, None),
                    ('parent', 'to', 'implementer', None, marked, marked, None),
                    ('answered', 'cc', 'implementer', None, None, marked, ids['first']),
                    ('answered', 'to', None, 'operator', marked, marked, None),
                    ('unrelated', 'cc', None, 'operator', None, marked, None),
                    ('unrelated', 'to', 'implementer', None, marked, marked, None),
                ])

    def test_import_step_refusal_discards_staging(self):
        from dataclasses import replace

        from relay_engine import identity_import, imports

        planner, implementer = 'fixture.planner', 'fixture.implementer'
        rows = (
            ('parent', planner, implementer, ('operator',), ()),
            ('denied', planner, 'operator', (), ()),
            ('reply', implementer, planner, ('operator',), ('parent', 'denied')),
        )
        write_relay = imports.import_relay_step
        write_identities = identity_import.import_identities_step

        for case in ('answer', 'identity', 'unrelated'):
            with self.subTest(case=case):
                migrate, root, turns, legacy, job_id = self._copied_import_fixture(case, rows)
                _, copied = self.checkpoint(root, job_id)
                job = self.job_path(root, job_id)
                original = source_snapshot(legacy)
                committed = source_snapshot(job / 'source')
                ids = {}

                def unfiltered(conn, project_id, relay, *, marked_at_ms):
                    if relay.subject == 'reply':
                        self.assertEqual(relay.answers, ())
                        relay = replace(relay, answers=(ids['denied'],))
                    relay_id = write_relay(conn, project_id, relay, marked_at_ms=marked_at_ms)
                    ids[relay.subject] = relay_id
                    return relay_id

                def wrong_top(conn, **fields):
                    self.assertIsNotNone(fields['top_seat_id'])
                    self.assertNotEqual(fields['top_seat_id'], fields['project_id'])
                    fields['top_seat_id'] = fields['project_id']
                    return write_identities(conn, **fields)

                def unexpected(conn, project_id, relay, *, marked_at_ms):
                    write_relay(conn, project_id, relay, marked_at_ms=marked_at_ms)
                    raise RuntimeError('unexpected fixture failure after a real relay step')

                if case == 'answer':
                    with mock.patch.object(imports, 'import_relay_step', side_effect=unfiltered):
                        report = migrate.import_staging(root, turns, job_id)
                    self.assertEqual(report.answers_listed(), [(2, 'relays/denied.md', 'not-received')])
                    self.assertIn(
                        'import refused: the import answers must name earlier relays of this project '
                        'that the sender holds and has opened, each once and none its parent',
                        report.unresolved(),
                    )
                elif case == 'identity':
                    with mock.patch.object(identity_import, 'import_identities_step', side_effect=wrong_top):
                        report = migrate.import_staging(root, turns, job_id)
                    self.assertIn(f"top_seat_mismatch: {copied['project_id']}", report.unresolved())
                else:
                    with mock.patch.object(imports, 'import_relay_step', side_effect=unexpected):
                        with self.assertRaisesRegex(RuntimeError, '^unexpected fixture failure after a real relay step$'):
                            migrate.import_staging(root, turns, job_id)

                attempt = self._assert_copy_retained_for_import(root, job_id, copied)
                self.assertEqual(source_snapshot(legacy), original)
                self.assertEqual(source_snapshot(job / 'source'), committed)
                recovered = migrate.import_staging(root, turns, job_id)
                phase, prepared = self.checkpoint(root, job_id)
                self.assertEqual(phase, 'import')
                self.assertEqual(prepared['import_attempt'], attempt)
                self.assertEqual((recovered.store_id, recovered.project_id),
                                 (attempt['store_id'], attempt['project_id']))
                self.assertEqual(source_snapshot(legacy), original)
                self.assertEqual(source_snapshot(job / 'source'), committed)

    def test_import_copied_receipt_mismatch_stops(self):
        row = ('parent', 'fixture.planner', 'fixture.implementer', ('operator',), ())
        migrate, root, turns, legacy, job_id = self._copied_import_fixture('receipt-mismatch', (row,))
        checkpoint = self.checkpoint(root, job_id)
        job = self.job_path(root, job_id)
        receipt = job / 'source' / '0' / 'rendered-receipt.json'
        original = source_snapshot(legacy)
        receipt.write_bytes(receipt.read_bytes() + b' ')
        damaged = source_snapshot(job / 'source')
        with self.assertRaises(migrate.CopiedSourceError) as failure:
            migrate.import_staging(root, turns, job_id)
        error = failure.exception
        self.assertEqual((error.reason, error.job_id, error.root_index, error.path),
                         ('copy-input-invalid', job_id, 0, receipt.name))
        self.assertIn(f'copy receipt digest differs from checkpoint: {receipt}', str(error))
        self.assertEqual(self.checkpoint(root, job_id), checkpoint)
        self.assertFalse((job / 'staging').exists())
        self.assertEqual(source_snapshot(legacy), original)
        self.assertEqual(source_snapshot(job / 'source'), damaged)

    def test_import_batch_restart_uses_fixed_inputs(self):
        import json

        from relay_engine import imports

        planner, implementer = 'fixture.planner', 'fixture.implementer'
        rows = (
            ('first', planner, implementer, ('operator',), ()),
            ('second', implementer, planner, ('operator',), ('first',)),
        )
        migrate, root, turns, legacy, job_id = self._copied_import_fixture('restart-batches', rows)
        _, copied = self.checkpoint(root, job_id)
        job = self.job_path(root, job_id)
        ledger = job / 'staging' / 'ledger.sqlite3'
        original = source_snapshot(legacy)
        committed = source_snapshot(job / 'source')
        marked = copied['marked_at_ms']
        write_relay = imports.import_relay_step

        def read_rows(db, query):
            with closing(db.execute(query)) as cursor:
                return cursor.fetchall()

        def provenance(db):
            return read_rows(db, 'SELECT r.subject,p.root_uuid,p.seq,p.rendered_path,p.source_sha256,'
                             'p.delivery_marked_at FROM imported_relays p '
                             'JOIN relays r ON r.id=p.relay_id ORDER BY p.seq')

        def semantic_digest(path):
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
                relays = read_rows(db, 'SELECT r.handle,r.subject,p.subject,r.project_id,r.created_at,'
                                   'r.body_sha256,r.header_bytes,r.sender_role,hex(b.body) FROM relays r '
                                   'LEFT JOIN relays p ON p.id=r.parent_id '
                                   'JOIN bodies b ON b.relay_id=r.id ORDER BY r.handle')
                recipients = read_rows(
                    db, 'SELECT r.subject,c.role,s.role,c.special,c.delivered_at,c.opened_at '
                    'FROM recipients c JOIN relays r ON r.id=c.relay_id '
                    'LEFT JOIN seats s ON s.id=c.seat_id ORDER BY r.handle,c.role',
                )
                source_rows = provenance(db)
            self.assertEqual([(row[1], row[2], row[3]) for row in relays],
                             [('first', None, copied['project_id']),
                              ('second', 'first', copied['project_id'])])
            self.assertEqual([(row[0], row[1], row[2], row[3], row[5]) for row in source_rows], [
                ('first', ROOT_ID, 1, 'relays/first.md', marked),
                ('second', ROOT_ID, 2, 'relays/second.md', marked),
            ])
            self.assertEqual({opened for _, _, _, _, _, opened in recipients}, {marked})
            self.assertEqual({delivered for _, role, _, _, delivered, _ in recipients if role == 'to'},
                             {marked})
            value = json.dumps((relays, recipients, source_rows), separators=(',', ':')).encode()
            return hashlib.sha256(value).hexdigest()

        def stop_in_second_batch(conn, project_id, relay, *, marked_at_ms):
            if relay.subject == 'second':
                # A separate connection sees only data already committed by the writer.
                with closing(sqlite3.connect(ledger.as_uri() + '?mode=ro', uri=True)) as db:
                    self.assertEqual(read_rows(db, 'SELECT subject FROM relays'), [('first',)])
                    self.assertEqual([(row[0], row[2], row[5]) for row in provenance(db)],
                                     [('first', 1, marked)])
                raise RuntimeError('stop after the first committed batch')
            return write_relay(conn, project_id, relay, marked_at_ms=marked_at_ms)

        expected = []

        def capture_before_prepare(path):
            self.assertEqual(path, ledger)
            expected.append(semantic_digest(path))
            raise RuntimeError('stop after both committed batches and before preparation')

        with mock.patch.object(migrate, '_IMPORT_BATCH_SIZE', 1):
            with mock.patch.object(imports, 'import_relay_step', side_effect=stop_in_second_batch):
                with self.assertRaisesRegex(RuntimeError, '^stop after the first committed batch$'):
                    migrate.import_staging(root, turns, job_id)
            attempt = self._assert_copy_retained_for_import(root, job_id, copied)
            self.assertEqual(source_snapshot(job / 'source'), committed)

            with mock.patch.object(store_steps, 'prepare_database', side_effect=capture_before_prepare):
                with self.assertRaisesRegex(RuntimeError, '^stop after both committed batches'):
                    migrate.import_staging(root, turns, job_id)
            self.assertEqual(self._assert_copy_retained_for_import(root, job_id, copied), attempt)
            self.assertEqual(len(expected), 1)

            earlier_ms = marked - 86_400_000
            with mock.patch.object(time, 'time', return_value=earlier_ms / 1_000), mock.patch.object(
                    time, 'time_ns', return_value=earlier_ms * 1_000_000):
                self.assertLess(time.time_ns() // 1_000_000, marked)
                report = migrate.import_staging(root, turns, job_id)

        self.assertEqual(report.unresolved(), ['team needs finished-or-running choice: fixture'])
        self.assertEqual((report.store_id, report.project_id), (attempt['store_id'], attempt['project_id']))
        self.assertEqual(semantic_digest(ledger), expected[0])
        with closing(sqlite3.connect(ledger.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            first_chain = self._staging_first_chain(db, report.project_id)
        receipt = {'size': ledger.stat().st_size, 'sha256': hashlib.sha256(ledger.read_bytes()).hexdigest()}
        self.assertEqual(self.checkpoint(root, job_id),
                         ('import', {**copied, 'import_attempt': attempt, 'prepared': receipt,
                                     'first_chain': first_chain}))
        self.assertEqual(set(ledger.parent.iterdir()), {ledger})
        self.assertEqual(source_snapshot(legacy), original)
        self.assertEqual(source_snapshot(job / 'source'), committed)

    def _check_fixture(self, label):
        return self._copied_import_fixture(label, (
            ('first', 'fixture.planner', 'fixture.implementer', ('operator',), ()),
            ('second', 'fixture.implementer', 'fixture.planner', ('operator',), ('first',)),
        ))

    def _check_projection(self, job):
        ledger = job / 'staging' / 'ledger.sqlite3'
        with closing(sqlite3.connect(ledger.as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
            instances = conn.execute(
                'SELECT name, closed_at FROM team_instances ORDER BY name').fetchall()
            relays = conn.execute(
                'SELECT r.handle, r.subject, p.handle, b.body, r.header_bytes '
                'FROM relays r JOIN bodies b ON b.relay_id=r.id '
                'LEFT JOIN relays p ON p.id=r.parent_id ORDER BY r.handle').fetchall()
            provenance = conn.execute(
                'SELECT r.handle, i.root_uuid, i.seq, i.delivery_marked_at '
                'FROM imported_relays i JOIN relays r ON r.id=i.relay_id '
                'ORDER BY r.handle, i.root_uuid, i.seq').fetchall()
            parties = conn.execute(
                'SELECT r.handle, p.role, s.role, p.special, p.delivered_at, p.opened_at, a.handle '
                'FROM recipients p JOIN relays r ON r.id=p.relay_id '
                'LEFT JOIN seats s ON s.id=p.seat_id LEFT JOIN relays a ON a.id=p.answered_by '
                'ORDER BY 1, 2, 3, 4').fetchall()
        return instances, relays, provenance, parties

    def _staging_first_chain(self, db, project_id):
        with closing(db.execute(
                'SELECT chain_id, predecessor_chain_id, predecessor_m, settle_job_id '
                'FROM approval_chains WHERE project_id = ?', (project_id,))) as cursor:
            rows = cursor.fetchall()
        self.assertEqual(len(rows), 1, 'staging ledger must have one first chain')
        chain, predecessor, predecessor_m, settle_job = rows[0]
        self.assertEqual((predecessor, predecessor_m, settle_job), (None, None, None))
        with closing(db.execute(
                'SELECT chain_id FROM authority_events WHERE project_id = ? AND kind = ?',
                (project_id, 'chain-start'))) as cursor:
            self.assertEqual([row[0] for row in cursor], [chain])
        return chain

    def _semantic_digest(self, ledger: Path, planned: Sequence[store_import.PlannedRelay], *,
                         checkpoint: dict, check_meta: bool = True) -> dict[str, list]:
        excluded = {('relays', 'id'), ('edges', 'id'),
                    ('approval_chains', 'chain_id'), ('approval_chains', 'minted_at')}

        def quoted(identifier):
            return '"' + identifier.replace('"', '""') + '"'

        with closing(sqlite3.connect(ledger.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            self.assertEqual(self._staging_first_chain(db, checkpoint['project_id']),
                             checkpoint['first_chain'])
            db.row_factory = sqlite3.Row
            tables = [row['name'] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")
                if not row['name'].startswith('sqlite_')]
            relay_rows = db.execute('SELECT id, project_id, handle FROM relays').fetchall()
            self.assertEqual(sorted(row['handle'] for row in relay_rows),
                             list(range(1, len(planned) + 1)))
            relay_identities = {row['id']: (row['project_id'], row['handle']) for row in relay_rows}
            relay_ids = {identity: relay_id for relay_id, identity in relay_identities.items()}
            result = {}
            for table in tables:
                # The one-column relay references in this schema all point to relays.id.
                relay_references = set()
                for key in db.execute(f'PRAGMA foreign_key_list({quoted(table)})'):
                    if key['table'] == 'relays':
                        self.assertEqual(key['to'], 'id')
                        relay_references.add(key['from'])
                rows = []
                for row in db.execute(f'SELECT * FROM {quoted(table)}'):
                    columns = []
                    for column in sorted(row.keys()):
                        if (table, column) in excluded:
                            continue
                        if (table == 'authority_events' and row['kind'] == 'chain-start'
                                and column in ('chain_id', 'at_ms')):
                            continue
                        value = row[column]
                        if column in relay_references and value is not None:
                            self.assertIn(value, relay_identities, f'{table}.{column}')
                            value = relay_identities[value]
                        elif (table, column) == ('relays', 'meta_sha256'):
                            project, handle = row['project_id'], row['handle']
                            relay = planned[handle - 1]
                            form = {
                                'import': '2.9.7',
                                'header_sha256': relay.header_sha256,
                                'parent': None if relay.parent is None else
                                relay_ids[project, relay.parent + 1],
                            }
                            if relay.answers:
                                form['answers'] = [relay_ids[project, pos + 1] for pos in relay.answers]
                            expected = hashlib.sha256(jcs.jcs_encode(form)).hexdigest()
                            if check_meta:
                                self.assertEqual(value, expected,
                                                 f'relays.meta_sha256 for {project}/{handle}')
                            value = ('meta', value == expected)
                        columns.append((column, value))
                    rows.append(tuple(columns))
                result[table] = sorted(rows, key=repr)
            return result

    def test_decide_records_and_rebuilds(self):
        migrate, root, turns, legacy, job_id = self._check_fixture('decide-rebuild')
        job = self.job_path(root, job_id)
        ledger = job / 'staging' / 'ledger.sqlite3'
        planned = store_import.plan_relays(migrate.read_copied_sources(root, turns, job_id)).relays
        migrate.import_staging(root, turns, job_id)
        marked = self.checkpoint(root, job_id)[1]['marked_at_ms']
        real_build = migrate._write_import_batches
        attempts = []

        def observe(conn, attempt, relays, identities):
            phase, durable = self.checkpoint(root, job_id)
            self.assertEqual(phase, 'copy')
            self.assertEqual(durable['decisions'], attempt['decisions'])
            self.assertEqual(durable['marked_at_ms'], marked)
            attempts.append(durable['decisions'])
            return real_build(conn, attempt, relays, identities)

        with mock.patch.object(migrate, '_write_import_batches', side_effect=observe):
            self.assertFalse(migrate.decide(root, turns, job_id, {'fixture': 'finished'}).unresolved())
            finished = self._check_projection(job)
            finished_semantic = self._semantic_digest(
                ledger, planned, checkpoint=self.checkpoint(root, job_id)[1])
            self.assertFalse(migrate.decide(root, turns, job_id, {'fixture': 'finished'}).unresolved())
            self.assertEqual(self._check_projection(job), finished)
            self.assertEqual(
                self._semantic_digest(ledger, planned, checkpoint=self.checkpoint(root, job_id)[1]),
                finished_semantic)
            self.assertFalse(migrate.decide(root, turns, job_id, {'fixture': 'running'}).unresolved())
            running = self._check_projection(job)
        self.assertEqual(attempts, [{'fixture': 'finished'}, {'fixture': 'finished'}, {'fixture': 'running'}])
        self.assertEqual(running[1:], finished[1:])
        self.assertIsNotNone(dict(finished[0])['fixture'])
        self.assertIsNone(dict(running[0])['fixture'])
        self.assertEqual({row[-1] for row in running[2]}, {marked})

    def test_decide_refuses_drift(self):
        migrate, root, turns, legacy, job_id = self._check_fixture('decide-drift')
        job = self.job_path(root, job_id)
        migrate.import_staging(root, turns, job_id)
        migrate.decide(root, turns, job_id, {'fixture': 'finished'})
        before = source_snapshot(job)
        changed = legacy / 'relays' / 'second.md'
        changed.write_bytes(changed.read_bytes() + b'changed')
        with self.assertRaisesRegex(migrate.NotQuiet, 'relays/second[.]md'):
            migrate.decide(root, turns, job_id, {'fixture': 'running'})
        self.assertEqual(source_snapshot(job), before)

    def test_decide_refuses_link_drift(self):
        for relative in ('relays/second.md', 'relays'):
            with self.subTest(relative=relative):
                label = 'decide-link-' + relative.replace('/', '-')
                migrate, root, turns, legacy, job_id = self._check_fixture(label)
                job = self.job_path(root, job_id)
                migrate.import_staging(root, turns, job_id)
                self.assertFalse(migrate.decide(root, turns, job_id, {'fixture': 'finished'}).unresolved())
                before = source_snapshot(job)
                changed = legacy / relative
                retained = legacy.parent / 'retained'
                changed.rename(retained)
                changed.symlink_to(retained, target_is_directory=retained.is_dir())

                with self.assertRaises(migrate.NotQuiet) as refused:
                    migrate.decide(root, turns, job_id, {'fixture': 'running'})
                self.assertEqual(str(refused.exception), f'legacy source link: {changed}')
                self.assertIsInstance(refused.exception.__cause__, migrate.LegacySourceLink)
                self.assertEqual(source_snapshot(job), before)

    def test_validation_needs_resolved_items(self):
        migrate, root, turns, _, job_id = self._check_fixture('decide-validate')
        job = self.job_path(root, job_id)
        migrate.import_staging(root, turns, job_id)
        report = migrate.decide(root, turns, job_id, {})
        self.assertEqual(report.unresolved(), ['team needs finished-or-running choice: fixture'])
        self.assertTrue((job / 'staging' / 'ledger.sqlite3').is_file())
        self.assertTrue(any((job / 'report').iterdir()))
        report = migrate.decide(root, turns, job_id, {'fixture': 'running'})
        self.assertFalse(report.unresolved())
        for table in ('project_routes', 'maintenance_holds'):
            self.assertEqual(turns.run(store_steps.Declared('read', {}), lambda conns:
                conns['catalogue'].execute(f'SELECT count(*) FROM {table}').fetchone()), (0,))

    def test_imported_approve_issues_nothing(self):
        from relay_engine import authority, imports, slips
        from relay_engine.tests.test_slips import IMPL, ORCH, PLANNER, SlipStore, draft

        fixture = SlipStore()
        # Reuse Authority's real admission context and canonical test rows.
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        conn = fixture.conn
        raw_header = b'PHASE: PLAN-REVIEW\nVERDICT: approve\n'
        historic = imports.ImportedRelay(
            fixture.clock - 2, 'PLAN-REVIEW', 'approve', 'legacy approval',
            IMPL.seat_id, IMPL.role, IMPL.team_instance_id, (PLANNER.seat_id,), (),
            None, None, raw_header + b'\nLegacy approval.\n',
            len(raw_header), hashlib.sha256(raw_header).hexdigest(),
        )
        conn.execute('BEGIN IMMEDIATE').close()
        historical_id = imports.import_relay_step(conn, IMPL.project_id, historic,
                                                  marked_at_ms=fixture.clock - 1)
        conn.execute(
            'INSERT INTO imported_relays '
            '(relay_id,root_uuid,seq,stamp,zone,utc_offset_s,rendered_path,origin,'
            'headers_json,source_sha256,original_phase,foreign_to_json,delivery_marked_at) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (historical_id, '01000000-0000-4000-8000-000000000000', 1,
             '20261118-190000', 'UTC', 0, 'legacy/approval.md', 'engine', '{}',
             hashlib.sha256(raw_header).hexdigest(), 'PLAN-REVIEW', None,
             fixture.clock - 1),
        ).close()
        conn.commit()
        self.assertEqual(conn.execute('SELECT count(*) FROM imported_relays WHERE relay_id=?',
                                      (historical_id,)).fetchone(), (1,))
        self.assertEqual(conn.execute('SELECT needs FROM relays WHERE id=?',
                                      (historical_id,)).fetchone(), ('none',))
        self.assertEqual(conn.execute('SELECT count(*) FROM snapshots').fetchone(), (0,))
        self.assertEqual(conn.execute('SELECT count(*) FROM verification_requests').fetchone(), (0,))
        parent_line = b'PARENT: ' + historical_id.encode('utf-8') + b'\n'
        plan = fixture.submit(draft(kind='PLAN', needs='review', to=IMPL.address,
                                    cc=ORCH.address, parent=historical_id, bundle='b1',
                                    refs=('file:' + str(fixture.plan),)).replace(
                                        parent_line, parent_line + b'BUNDLE: b1\n', 1))
        self.assertIsNotNone(conn.execute('SELECT bundle_id FROM relays WHERE id=?', (plan.relay_id,)).fetchone()[0])
        refused = fixture.issue(plan, ORCH)
        self.assertIsNone(fixture.slip(refused))
        conn.execute('BEGIN IMMEDIATE').close()
        try:
            answer = authority.act_entry(conn, IMPL.seat_id, slips.Effect('commit', 'repo-1'),
                                         fixture.clock)
            self.assertEqual((answer.outcome, answer.code), ('deny', 'authority.lineage-incomplete'))
        finally:
            conn.rollback()
        approval = fixture.submit(draft(kind='PLAN-REVIEW', verdict='approve',
                                        parent=plan.relay_id, to=PLANNER.address,
                                        cc=fixture.issuers,
                                        refs=('file:' + str(fixture.plan),)), IMPL)
        fixture.verify(approval)
        fixture.issued(fixture.issue(approval, ORCH))

    def test_phase_crash_semantic_digest(self):
        migrate, root, turns, _, job_id = self._check_fixture('phase-restart')
        job = self.job_path(root, job_id)
        ledger = job / 'staging' / 'ledger.sqlite3'
        planned = store_import.plan_relays(migrate.read_copied_sources(root, turns, job_id)).relays
        self.maxDiff = None
        migrate.import_staging(root, turns, job_id)
        decisions = {'fixture': 'running'}
        self.assertFalse(migrate.decide(root, turns, job_id, decisions).unresolved())
        _, original = self.checkpoint(root, job_id)
        expected = self._semantic_digest(ledger, planned, checkpoint=original)
        marker = original['marked_at_ms']
        real_checkpoint = store_steps.Journal.checkpoint

        def generated_ids():
            with closing(sqlite3.connect(ledger.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
                return tuple({row[0] for row in db.execute(f'SELECT id FROM {table}')}
                             for table in ('relays', 'edges'))

        expected_ids = generated_ids()
        rebuilt_with_new_ids = False
        for boundary in ('copy', 'import', 'check'):
            with self.subTest(boundary=boundary):
                hit = []

                def interrupt(journal, phase, data):
                    real_checkpoint(journal, phase, data)
                    if phase == boundary:
                        hit.append(phase)
                        raise InterruptedCopy(phase)

                with mock.patch.object(store_steps.Journal, 'checkpoint', interrupt):
                    with self.assertRaisesRegex(InterruptedCopy, boundary):
                        migrate.decide(root, turns, job_id, decisions)
                self.assertEqual(hit, [boundary])
                durable_phase, durable = self.checkpoint(root, job_id)
                self.assertEqual(durable_phase, boundary)
                with mock.patch.object(migrate, '_write_import_batches',
                                       wraps=migrate._write_import_batches) as writer:
                    if boundary in ('import', 'check'):
                        self.assertFalse(migrate.import_staging(root, turns, job_id).unresolved())
                        writer.assert_not_called()
                        self.assertEqual(hashlib.sha256(ledger.read_bytes()).hexdigest(),
                                         durable['prepared']['sha256'])
                        checkpoint = self.checkpoint(root, job_id)
                        self.assertEqual(self._semantic_digest(ledger, planned,
                                                              checkpoint=checkpoint[1]), expected)
                        self.assertEqual(checkpoint, (boundary, durable))
                    if boundary != 'check':
                        self.assertFalse(migrate.decide(root, turns, job_id, decisions).unresolved())
                        writer.assert_called_once()
                        self.assertEqual(writer.call_args.args[1], durable['import_attempt'])
                phase, resumed = self.checkpoint(root, job_id)
                self.assertEqual(self._semantic_digest(ledger, planned, checkpoint=resumed), expected)
                self.assertEqual(phase, 'check')
                self.assertEqual(resumed['marked_at_ms'], marker)
                if boundary != 'check':
                    rebuilt_with_new_ids |= all(after != before for after, before in
                                               zip(generated_ids(), expected_ids, strict=True))
        self.assertTrue(rebuilt_with_new_ids)

        zero_hash = '0' * 64
        controls = (
            ('created_at', 'UPDATE relays SET created_at = (SELECT max(created_at) FROM relays) + 1 '
                           'WHERE handle = (SELECT max(handle) FROM relays)', ()),
            ('source_sha256', 'UPDATE imported_relays SET source_sha256 = ? WHERE rowid = '
                              '(SELECT min(rowid) FROM imported_relays)', (zero_hash,)),
            ('edge_spelling', "UPDATE edges SET spelling = spelling || 'x'", ()),
            ('top_seat', 'UPDATE projects SET top_seat_id = ? WHERE id = ?', ()),
            ('delivered_at', 'UPDATE recipients SET delivered_at = delivered_at + 1 WHERE rowid = '
                             "(SELECT min(rowid) FROM recipients WHERE role = 'to')", ()),
            ('meta_without_ids', 'UPDATE relays SET meta_sha256 = ? WHERE handle = 1', (zero_hash,)),
            ('meta_with_parent', 'UPDATE relays SET meta_sha256 = ? WHERE handle = 2', (zero_hash,)),
        )
        for name, statement, params in controls:
            with self.subTest(control=name), tempfile.TemporaryDirectory(dir=self.scratch) as directory:
                control_job = Path(directory)
                control_ledger = control_job / 'staging' / 'ledger.sqlite3'
                control_ledger.parent.mkdir()
                with (closing(sqlite3.connect(ledger.as_uri() + '?mode=ro&immutable=1', uri=True)) as original,
                      closing(sqlite3.connect(control_ledger)) as changed):
                    original.backup(changed)
                    changed.execute('PRAGMA foreign_keys = ON').close()
                    if name == 'edge_spelling':
                        self.assertEqual(changed.execute('SELECT count(*) FROM edges').fetchone(), (1,))
                    if name == 'top_seat':
                        project, top = changed.execute('SELECT id, top_seat_id FROM projects').fetchone()
                        seats = dict(changed.execute(
                            'SELECT s.role, s.id FROM seats s JOIN team_instances t '
                            'ON t.id = s.team_instance_id WHERE t.project_id = ?', (project,)))
                        self.assertEqual(top, seats['planner'])
                        self.assertNotEqual(top, seats['implementer'])
                        params = seats['implementer'], project
                    with changed:
                        changed.execute(statement, params).close()
                        self.assertEqual(changed.execute('SELECT changes()').fetchone(), (1,))
                        if name == 'top_seat':
                            self.assertEqual(changed.execute(
                                'SELECT s.role FROM projects p JOIN seats s ON s.id = p.top_seat_id '
                                'JOIN team_instances t ON t.id = s.team_instance_id '
                                'WHERE p.id = ? AND t.project_id = p.id', (project,)).fetchone(),
                                ('implementer',))
                actual = self._semantic_digest(control_ledger, planned, checkpoint=resumed,
                                               check_meta=not name.startswith('meta_'))
                self.assertNotEqual(actual, expected)

    def test_store_id_binding(self):
        migrate, root, turns, _, job_id = self._check_fixture('phases-store-id')
        job = self.job_path(root, job_id)
        before = source_snapshot(job)
        with closing(sqlite3.connect(store_layout.catalogue_path(root))) as conn, conn:
            conn.execute('UPDATE catalogue_identity SET store_id=? WHERE id=1', (PRIOR_STORE,)).close()
        for phase, args in ((migrate.import_staging, ()), (migrate.decide, ({'fixture': 'running'},))):
            with self.subTest(phase=phase.__name__), mock.patch.object(
                    migrate, '_fingerprint', side_effect=AssertionError('orphan fingerprinted')):
                with self.assertRaises(migrate.JobOrphaned):
                    phase(root, turns, job_id, *args)
                self.assertEqual(source_snapshot(job), before)

    def test_copy_never_opens_in_place(self):
        root, turns, legacy = self.fixture('raw-copy')
        original = source_snapshot(legacy)
        migrate = self.producer('copy')
        connect = sqlite3.connect
        sqlite_sources = []

        def guarded(database, *args, **kwargs):
            value = os.fsdecode(database)
            candidate = Path(unquote(urlsplit(value).path) if value.startswith('file:') else value)
            if candidate.resolve().is_relative_to(legacy):
                sqlite_sources.append(candidate)
                self.fail(f'SQLite opened the legacy source: {candidate}')
            return connect(database, *args, **kwargs)

        with mock.patch.object(sqlite3, 'connect', guarded):
            job_id = self.start(migrate, root, turns, legacy)
            self.quiet(migrate, root, turns, job_id)
            self.assertEqual(self.checkpoint(root, job_id)[0], 'quiet')
            second = source_snapshot(legacy)
            migrate.copy(root, turns, job_id)
        self.assertEqual(sqlite_sources, [])
        self.assertEqual(source_snapshot(legacy), original)
        self.assertEqual(second, original)
        wanted = ('ledger.db', 'ledger.db-wal', 'ledger.db-shm')
        for name, copied in self.copied_files(root, job_id, wanted).items():
            dev, ino, size, _, content = second[f'.engine/{name}']
            stat = copied.stat()
            self.assertEqual((stat.st_size, hashlib.sha256(copied.read_bytes()).digest()),
                             (size, hashlib.sha256(content).digest()))
            self.assertFalse(copied.is_symlink())
            self.assertFalse(copied.parent.is_symlink())
            self.assertFalse(copied.parent.parent.is_symlink())
            self.assertNotEqual((stat.st_dev, stat.st_ino), (dev, ino))
        self.assertEqual(self.checkpoint(root, job_id)[0], 'copy')

    def test_copy_refuses_legacy_source_link(self):
        control = self.fixture('link-plain-control')
        self.assertFalse((control[2] / '.engine' / 'ledger.db').is_symlink())
        migrate = self.producer('copy')
        job_id = self.start(migrate, *control)
        self.quiet(migrate, *control[:2], job_id)
        migrate.copy(*control[:2], job_id)
        self.assertEqual(self.checkpoint(control[0], job_id)[0], 'copy')

        cases = (
            ('enumerated internal', 'relays/discovered.md', 'internal'),
            ('enumerated dangling', 'relays/discovered.md', 'missing'),
            ('consumed leaf', '.engine/ledger.db', 'external'),
            ('consumed directory', '.engine', 'directory'),
            ('substituted leaf', '.engine/ledger.db', 'swap'),
        )
        for label, relative, target_kind in cases:
            with self.subTest(case=label):
                self.assert_link_refused(migrate, label, relative, target_kind)

    def assert_link_refused(self, migrate, label, relative, target_kind):
        root, turns, legacy = self.fixture(label)
        job_id = self.start(migrate, root, turns, legacy)
        entry = legacy / relative
        outside = legacy.parent / 'outside'
        sentinel = outside
        if target_kind == 'directory':
            outside.mkdir()
            sentinel = outside / 'ledger.db'
        if target_kind == 'internal':
            sentinel = legacy / 'relays' / 'notice.md'
        if target_kind not in ('missing', 'internal'):
            sentinel.write_bytes(b'untouchable sentinel')
        self.quiet(migrate, root, turns, job_id)
        checkpoint = self.checkpoint(root, job_id)
        target = outside if target_kind == 'directory' else sentinel
        target_stats = [path.stat() for path in {target, sentinel} if path.exists()]
        moved = legacy.parent / 'before-substitution'

        def install_link():
            if entry.exists():
                entry.rename(moved)
            entry.symlink_to(target, target_is_directory=target_kind == 'directory')

        if target_kind != 'swap':
            install_link()
        before = source_snapshot(legacy)
        before_target = sentinel.read_bytes() if sentinel.exists() else None
        access = []
        substitutions = []

        def inspect_open(name, dir_fd):
            if target_kind == 'swap' and not substitutions and self.names_entry(name, dir_fd, entry):
                install_link()
                substitutions.append(entry)

        def inspect_target(fd, name, dir_fd):
            actual = os.fstat(fd)
            through_entry = self.names_entry(name, dir_fd, entry)
            if (through_entry or target_kind != 'internal') and any(
                    os.path.samestat(actual, stat) for stat in target_stats):
                access.append(actual.st_ino)

        scandir = os.scandir

        def inspect_walk(folder):
            # scandir can enter a directory directly, or consume a descriptor already checked above.
            if not isinstance(folder, int) and target_kind == 'directory':
                candidate = Path(folder)
                if candidate.is_relative_to(entry) or candidate.is_relative_to(target):
                    access.append(str(candidate))
            return scandir(folder)

        with self.observe_opens(inspect_open, inspect_target), mock.patch.object(
                os, 'scandir', inspect_walk), self.assertRaises(
                (OSError, ValueError, migrate.NotQuiet)) as error:
            migrate.copy(root, turns, job_id)
        self.assertIn(str(entry), str(error.exception))
        self.assertEqual(access, [])
        self.assertEqual(self.checkpoint(root, job_id), checkpoint)
        self.assertFalse((self.job_path(root, job_id) / 'source').exists())
        if target_kind == 'swap':
            self.assertEqual(substitutions, [entry])
            self.assertEqual(entry.readlink(), target)
            self.assertEqual(moved.read_bytes(), before[relative][-1])
            del before[relative]
            before[relative] = ('link', str(target))
        self.assertEqual(source_snapshot(legacy), before)
        self.assertEqual(sentinel.read_bytes() if sentinel.exists() else None, before_target)

    def test_store_id_binding_before_copy(self):
        root, turns, legacy = self.fixture('orphan-before-quiet')
        other = self.fixture('orphan-before-copy')
        migrate = self.producer('quiet')
        first = self.start(migrate, root, turns, legacy)
        second = self.start(migrate, *other)
        self.quiet(migrate, *other[:2], second)

        for (store, runner, source), job_id, phase in (
                ((root, turns, legacy), first, 'quiet'), (other, second, 'copy')):
            with self.subTest(phase=phase):
                before = self.checkpoint(store, job_id)
                before_source = source_snapshot(source)
                current = self.store_id(runner)

                def replace_identity(conns):
                    conns['catalogue'].execute(
                        'UPDATE catalogue_identity SET store_id=?', (PRIOR_STORE,),
                    ).close()
                runner.run(store_steps.Declared('written', {}), replace_identity)
                self.assertNotEqual(self.store_id(runner), current)

                def guard(name, dir_fd):
                    if isinstance(name, int):
                        return
                    candidate = Path(os.fsdecode(name))
                    if candidate.is_absolute() and candidate.is_relative_to(source):
                        self.fail(f'orphaned job accessed {candidate}')
                    if dir_fd is not None and candidate.name in {
                            '.engine', 'ledger.db', 'ledger.db-wal', 'ledger.db-shm', 'notice.md'}:
                        self.fail(f'orphaned job accessed {candidate}')

                def check_path(operation):
                    def checked(name, *args, **kwargs):
                        guard(name, kwargs.get('dir_fd'))
                        return operation(name, *args, **kwargs)
                    return checked

                status = mock.Mock(side_effect=AssertionError('orphaned job read status'))
                fresh = store_steps.DirectTurns(store)
                with self.observe_opens(guard), mock.patch.object(
                        os, 'stat', check_path(os.stat)), mock.patch.object(
                        os, 'lstat', check_path(os.lstat)), mock.patch.object(
                        os, 'scandir', check_path(os.scandir)), self.assertRaises(migrate.JobOrphaned):
                    if phase == 'quiet':
                        self.quiet(migrate, store, fresh, job_id, status=status)
                    else:
                        migrate.copy(store, fresh, job_id)
                status.assert_not_called()
                self.assertEqual(source_snapshot(source), before_source)
                self.assertEqual(self.checkpoint(store, job_id), before)
                self.assertFalse((self.job_path(store, job_id) / 'source').exists())

    def test_copy_checkpoint_resume(self):
        root, turns, legacy = self.fixture('interrupted')
        self.assertFalse((root / 'migrations').exists())
        migrate = self.producer('copy')
        # Three jobs use the same bytes and fingerprint from the same legacy root.
        jobs = [self.start(migrate, root, turns, legacy, name=name)
                for name in ('reference', 'before-publish', 'before-checkpoint')]
        manifests = {job_id: self.checkpoint(root, job_id)[1] for job_id in jobs}
        for job_id in jobs:
            self.quiet(migrate, root, turns, job_id)
        reference, before_publish, before_checkpoint = jobs
        migrate.copy(root, turns, reference)
        clean = self.completed_copy(root, reference, manifests[reference])

        rename, replace = os.rename, os.replace

        def interrupt_publication(native):
            def move(origin, destination, *args, **kwargs):
                if Path(os.fsdecode(destination)).name == 'source':
                    raise InterruptedCopy('before publication')
                return native(origin, destination, *args, **kwargs)
            return move

        with mock.patch.object(os, 'rename', interrupt_publication(rename)), mock.patch.object(
                os, 'replace', interrupt_publication(replace)), self.assertRaisesRegex(
                InterruptedCopy, 'before publication'):
            migrate.copy(root, turns, before_publish)
        self.assertFalse((self.job_path(root, before_publish) / 'source').exists())

        checkpoint = store_steps.Journal.checkpoint

        def interrupt_checkpoint(journal, phase, data):
            if phase == 'copy':
                raise InterruptedCopy('before durable copy checkpoint')
            return checkpoint(journal, phase, data)

        with mock.patch.object(store_steps.Journal, 'checkpoint', interrupt_checkpoint), \
                self.assertRaisesRegex(InterruptedCopy, 'before durable copy checkpoint'):
            migrate.copy(root, turns, before_checkpoint)

        relay = legacy / 'relays' / 'notice.md'
        original, stat = relay.read_bytes(), relay.stat()
        for job_id in (before_publish, before_checkpoint):
            with self.subTest(job=job_id):
                self.assertEqual(self.checkpoint(root, job_id)[0], 'quiet')
                relay.write_bytes(b'drift following interruption')
                try:
                    with self.assertRaises(migrate.NotQuiet):
                        migrate.copy(root, store_steps.DirectTurns(root), job_id)
                    self.assertEqual(self.checkpoint(root, job_id)[0], 'quiet')
                finally:
                    relay.write_bytes(original)
                    os.utime(relay, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                migrate.copy(root, store_steps.DirectTurns(root), job_id)
                self.assertEqual(self.completed_copy(root, job_id, manifests[job_id]), clean)

    def completed_copy(self, root, job_id, manifest):
        path = self.job_path(root, job_id)
        phase, data = self.checkpoint(root, job_id)
        identity = {manifest['project_name']: '<project-name>',
                    manifest['project_id']: '<project-id>'}

        def normalize(value):
            if isinstance(value, dict):
                return {key: normalize(item) for key, item in value.items()}
            if isinstance(value, list):
                return [normalize(item) for item in value]
            if isinstance(value, str):
                return identity.get(value, value.replace(job_id, '<job>'))
            return value

        self.assertEqual(phase, 'copy')
        files = {}
        for name, entry in source_snapshot(path / 'source').items():
            if name.endswith(('/ledger.db', '/ledger.db-wal', '/ledger.db-shm')):
                files[name] = entry[-1]
        self.assertEqual(len(files), 3)
        return normalize(data), files

    def _cutover_fixture(self, label, *, takeover_project=None, paired=False, third=False,
                         marker_folders=('seats', 'drafts')):
        migrate, root, turns, legacy, job_id = self._copied_import_fixture(label, (
            ('first', 'fixture.planner', 'fixture.implementer', ('operator',), ()),
            ('second', 'fixture.implementer', 'fixture.planner', ('operator',), ('first',)),
        ), cutover=True, takeover_project=takeover_project, paired=paired, third=third,
            marker_folders=marker_folders)
        self.assertFalse(migrate.decide(root, turns, job_id, {'fixture': 'running'}).unresolved())
        return migrate, root, turns, legacy, job_id

    def _first_pointer_fixture(self, label):
        records_seal.retire(self)
        fixture = self._cutover_fixture(label)
        _, root, _, _, job = fixture
        seal = root.parent / 'seal'
        seal.mkdir(mode=0o700)
        return fixture, seal, self.checkpoint(root, job)[1]

    def _first_pointer(self, seal, project):
        with approval_seal.install_for_root(seal, clock_ms=lambda: NOW_MS, report=lambda _: None):
            if approval_seal.folder_state(project) == 'absent':
                return None
            return approval_seal.current_chain(project)

    def test_cutover_sets_first_pointer_before_activation(self):
        fixture, seal, data = self._first_pointer_fixture('pointer-before-active')
        migrate, root, turns, _, job = fixture
        project, first_chain = data['project_id'], data['first_chain']
        original = store_layout.activate_project
        observed = []

        def activate(conn, project_id):
            observed.append(self._first_pointer(seal, project_id))
            return original(conn, project_id)

        with mock.patch.object(store_layout, 'activate_project', side_effect=activate):
            migrate.cutover(root, turns, job, NOW_MS + 1, seal_root=seal)
        self.assertEqual(observed, [first_chain])
        self.assertEqual(self._cutover_route(turns, project), 'active')

    def test_cutover_stops_before_activation_when_seal_cannot_install(self):
        fixture, seal, data = self._first_pointer_fixture('pointer-no-install')
        migrate, root, turns, _, job = fixture
        with approval_seal.install_for_root(seal, clock_ms=lambda: NOW_MS, report=lambda _: None):
            with self.assertRaisesRegex(RuntimeError, 'seal_already_installed'):
                migrate.cutover(root, turns, job, NOW_MS + 1, seal_root=seal)
        self.assertEqual(self._cutover_route(turns, data['project_id']), 'creating')
        self.assertIsNone(self._first_pointer(seal, data['project_id']))

    def test_cutover_resume_after_pointer(self):
        fixture, seal, data = self._first_pointer_fixture('pointer-before-receipt')
        migrate, root, turns, _, job = fixture
        project, first_chain = data['project_id'], data['first_chain']

        def cutover():
            migrate.cutover(root, turns, job, NOW_MS + 1, seal_root=seal)

        self._cancel_cut_at(fixture, 'cutover-pointer', 'receipt', cutover)
        self.assertEqual(self._cutover_route(turns, project), 'creating')
        self.assertEqual(self._first_pointer(seal, project), first_chain)
        cutover()
        self.assertEqual(self._cutover_route(turns, project), 'active')
        self.assertEqual(self._first_pointer(seal, project), first_chain)

    def _pointer_takeover(self, fixture, stamp):
        migrate, root, _, legacy, _ = fixture
        turns = store_steps.DirectTurns(root)
        job = migrate.start(root, turns, migrate.MigrationManifest('takeover', 'fixture', (legacy,)),
                            stamp)
        self.quiet(migrate, root, turns, job)
        migrate.copy(root, turns, job)
        self.assertFalse(migrate.decide(root, turns, job, {'fixture': 'running'}).unresolved())
        return migrate, root, turns, legacy, job

    def _pointer_cutover(self, fixture, seal, *, stamp=NOW_MS + 1):
        migrate, root, turns, _, job = fixture
        return migrate.cutover(root, turns, job, stamp, seal_root=seal)

    def test_cutover_refuses_foreign_pointer(self):
        fixture, seal, data = self._first_pointer_fixture('foreign-pointer')
        _, root, turns, _, job = fixture
        project, first_chain = data['project_id'], data['first_chain']
        ledger = self.job_path(root, job) / 'staging' / 'ledger.sqlite3'
        with approval_seal.install_for_root(seal, clock_ms=lambda: NOW_MS, report=lambda _: None):
            with ledger.open('rb') as handle:
                approval_seal.set_current(project, PROJECT, ledger_fd=handle.fileno(),
                                          expected=None, bind='first')
        self.assertNotEqual(PROJECT, first_chain)
        with self.assertRaisesRegex(approvals.RecordsFault, 'authority.store-reverted'):
            self._pointer_cutover(fixture, seal)
        self.assertEqual(self._first_pointer(seal, project), PROJECT)
        self.assertEqual(self._cutover_route(turns, project), 'creating')

    def test_takeover_after_undo_moves_pointer(self):
        fixture, seal, data = self._first_pointer_fixture('undo-pointer')
        migrate, root, turns, _, job = fixture
        self._pointer_cutover(fixture, seal)
        self._undo_call(migrate, root, turns, job)
        takeover = self._pointer_takeover(fixture, NOW_MS + 10)
        next_data = self.checkpoint(root, takeover[-1])[1]
        self._pointer_cutover(takeover, seal, stamp=NOW_MS + 11)
        self.assertNotEqual(data['first_chain'], next_data['first_chain'])
        self.assertEqual(self._first_pointer(seal, data['project_id']), next_data['first_chain'])
        self.assertEqual(self._cutover_route(takeover[2], data['project_id']), 'active')

    def test_takeover_after_cancelled_takeover_moves_pointer(self):
        fixture, seal, data = self._first_pointer_fixture('undo-cancel-pointer')
        migrate, root, turns, _, job = fixture
        self._pointer_cutover(fixture, seal)
        self._undo_call(migrate, root, turns, job)
        middle = self._pointer_takeover(fixture, NOW_MS + 10)
        self._cancel_cut_at(middle, 'move', 'intent',
                            lambda: self._pointer_cutover(middle, seal, stamp=NOW_MS + 11))
        self._cancel_call(middle)
        last = self._pointer_takeover(middle, NOW_MS + 20)
        last_data = self.checkpoint(root, last[-1])[1]
        self._pointer_cutover(last, seal, stamp=NOW_MS + 21)
        self.assertEqual(self._first_pointer(seal, data['project_id']), last_data['first_chain'])
        self.assertEqual(self._cutover_route(last[2], data['project_id']), 'active')

    def test_unreceipted_intent_keeps_its_observed_before(self):
        fixture, seal, data = self._first_pointer_fixture('narrow-previous-pointer')
        project, first_chain = data['project_id'], data['first_chain']
        self._cancel_cut_at(fixture, 'cutover-pointer', 'receipt',
                            lambda: self._pointer_cutover(fixture, seal))
        self._cancel_call(fixture)
        middle = self._pointer_takeover(fixture, NOW_MS + 10)
        middle_chain = self.checkpoint(middle[1], middle[-1])[1]['first_chain']
        middle_cutover = lambda: self._pointer_cutover(middle, seal, stamp=NOW_MS + 11)
        self._cancel_cut_at(middle, 'cutover-pointer', 'receipt', middle_cutover)
        self.assertEqual(self._first_pointer(seal, project), middle_chain)
        with approval_seal.install_for_root(seal, clock_ms=lambda: NOW_MS, report=lambda _: None):
            approval_seal.clear_current(project, expected=middle_chain)
        with self.assertRaisesRegex(approvals.RecordsFault, 'authority.store-reverted'):
            middle_cutover()
        self.assertEqual(self._cutover_route(middle[2], project), 'creating')
        self._cancel_call(middle)
        last = self._pointer_takeover(middle, NOW_MS + 20)
        with self.assertRaisesRegex(approvals.RecordsFault, 'authority.store-reverted'):
            self._pointer_cutover(last, seal, stamp=NOW_MS + 21)
        with approval_seal.install_for_root(seal, clock_ms=lambda: NOW_MS, report=lambda _: None):
            approval_seal.return_current(project, first_chain, expected=None)
        self._pointer_cutover(last, seal, stamp=NOW_MS + 21)
        self.assertEqual(self._cutover_route(last[2], project), 'active')

    def test_lineage_unreadable_prior_refuses(self):
        fixture, seal, data = self._first_pointer_fixture('unreadable-previous-pointer')
        migrate, root, turns, _, job = fixture
        self._pointer_cutover(fixture, seal)
        self._undo_call(migrate, root, turns, job)
        last = self._pointer_takeover(fixture, NOW_MS + 10)
        (self.job_path(root, job) / 'job.sqlite3').unlink()
        before = source_snapshot(seal)
        with self.assertRaisesRegex(approvals.RecordsFault, 'authority.store-reverted'):
            self._pointer_cutover(last, seal, stamp=NOW_MS + 11)
        self.assertEqual(source_snapshot(seal), before)
        self.assertEqual(self._cutover_route(last[2], data['project_id']), 'creating')

    def test_cutover_rejects_changed_seal_root(self):
        fixture, seal, data = self._first_pointer_fixture('changed-seal-root')
        run = lambda: self._pointer_cutover(fixture, seal)
        self._cancel_cut_at(fixture, 'cutover-pointer', 'receipt', run)
        _, root, turns, _, job = fixture
        alternate = root.parent / 'other-seal'
        before = source_snapshot(root)
        with self.assertRaises(ValueError) as refused:
            self._pointer_cutover(fixture, alternate)
        self.assertEqual(refused.exception.store_refusal,
                         ('store-migration-refusal-seal-root-changed', {'job': job}))
        self.assertEqual(source_snapshot(root), before)
        self.assertFalse(alternate.exists())
        displaced = seal.with_name('displaced-seal')
        seal.rename(displaced)
        seal.mkdir(mode=0o700)
        with self.assertRaises(ValueError):
            run()
        self.assertEqual(source_snapshot(root), before)
        seal.rmdir()
        displaced.rename(seal)
        run()
        self.assertEqual(self._cutover_route(turns, data['project_id']), 'active')

    def test_cutover_resume_each_pointer_state(self):
        for state in ('before', 'own', 'foreign'):
            with self.subTest(state=state):
                fixture, seal, data = self._first_pointer_fixture('resume-pointer-' + state)
                project, chain = data['project_id'], data['first_chain']
                run = lambda: self._pointer_cutover(fixture, seal)
                method = 'receipt' if state == 'own' else 'intent'
                self._cancel_cut_at(fixture, 'cutover-pointer', method, run, after=method == 'intent')
                if state == 'foreign':
                    _, root, _, _, _ = fixture
                    ledger = store_layout.ledger_path(root, project)
                    with approval_seal.install_for_root(seal, clock_ms=lambda: NOW_MS,
                                                        report=lambda _: None):
                        with ledger.open('rb') as handle:
                            approval_seal.set_current(project, PROJECT, ledger_fd=handle.fileno(),
                                                      expected=None, bind='first')
                    with self.assertRaisesRegex(approvals.RecordsFault, 'authority.store-reverted'):
                        run()
                    self.assertEqual(self._cutover_route(fixture[2], project), 'creating')
                    self.assertEqual(self._first_pointer(seal, project), PROJECT)
                    continue
                run()
                self.assertEqual(self._cutover_route(fixture[2], project), 'active')
                self.assertEqual(self._first_pointer(seal, project), chain)

    def test_takeover_after_cancel_moves_pointer(self):
        fixture, seal, data = self._first_pointer_fixture('cancel-pointer')
        self._cancel_cut_at(fixture, 'cutover-pointer', 'receipt',
                            lambda: self._pointer_cutover(fixture, seal), after=True)
        self._cancel_call(fixture)
        last = self._pointer_takeover(fixture, NOW_MS + 10)
        last_data = self.checkpoint(last[1], last[-1])[1]
        self._pointer_cutover(last, seal, stamp=NOW_MS + 11)
        self.assertEqual(self._first_pointer(seal, data['project_id']), last_data['first_chain'])
        self.assertEqual(self._cutover_route(last[2], data['project_id']), 'active')

    def test_undo_open_after_mint(self):
        fixture, seal, data = self._first_pointer_fixture('undo-open-after-mint')
        migrate, root, turns, _, job = fixture
        project = data['project_id']
        self._pointer_cutover(fixture, seal)
        with closing(store_layout.open_ledger(root, project)) as conn:
            self.assertEqual(approvals._current_chain(conn, project), data['first_chain'])
            self.assertIsNone(migrate.first_v3_write(conn))
        self._undo_call(migrate, root, turns, job)
        self.assertEqual(self.checkpoint(root, job)[0], 'undo')
        self.assertEqual(self._first_pointer(seal, project), data['first_chain'])

    def test_migrated_first_claim_records(self):
        from dataclasses import replace
        from relay_engine import header, slips, submit

        fixture, seal, data = self._first_pointer_fixture('first-claim')
        _, root, _, _, _ = fixture
        project = data['project_id']
        self._pointer_cutover(fixture, seal)
        team, repo = str(uuid.uuid4()), str(uuid.uuid4())
        planner = submit.SeatRef(str(uuid.uuid4()), 'claim-pair.planner', 'planner', team, project)
        builder = submit.SeatRef(str(uuid.uuid4()), 'claim-pair.implementer', 'implementer', team,
                                 project)

        class Directory:
            def resolve(self, address, sender):
                for seat in (planner, builder):
                    if address == seat.address and sender.project_id == project:
                        return seat
                raise header.AddressRefused('unknown fixture seat')

            def has_repository(self, name):
                return name in (repo, 'claim-repo')

            def checkout(self, repository):
                return None

        with (approval_seal.install_for_root(seal, clock_ms=lambda: NOW_MS, report=lambda _: None),
              closing(store_layout.open_ledger(root, project)) as conn):
            with conn:
                conn.execute("INSERT INTO team_instances (id, project_id, name, level, opened_at, "
                             "opened_by) VALUES (?, ?, 'claim-pair', 'pair', ?, 'operator')",
                             (team, project, NOW_MS)).close()
                for seat in (planner, builder):
                    conn.execute("INSERT INTO seats VALUES (?, ?, ?, 'occupied')",
                                 (seat.seat_id, team, seat.role)).close()
                    conn.execute("INSERT INTO seat_occupants (id, seat_id, key_id, key_verifier, "
                                 "issued_at) VALUES (?, ?, ?, 'fixture', ?)",
                                 (str(uuid.uuid4()), seat.seat_id, str(uuid.uuid4()), NOW_MS)).close()
                conn.execute("INSERT INTO repositories VALUES (?, ?, 'claim-repo')",
                             (repo, project)).close()

            ctx = submit.SubmitContext(
                planner, submit.GitState(repo, 'a' * 40, 'main', 2, '0' * 64),
                lambda: NOW_MS, Directory(), str(uuid.uuid4()), after_admit=slips.on_admitted,
                after_admit_writes=slips.AFTER_ADMIT_WRITES, after_rollback=slips.after_rollback,
            )
            grant = submit.submit(conn, ctx, b"""KIND: IMPL
TO: claim-pair.implementer
BUNDLE: migrated-claim
NEEDS: act
SUBJECT: Grant a scratch implementation.
REPO: claim-repo

Fixture grant.
""")
            ctx = replace(ctx, sender=builder, submission_key=str(uuid.uuid4()))
            claim = submit.submit(conn, ctx, f"""KIND: IMPL
TO: claim-pair.planner
PARENT: {grant.relay_id}
NEEDS: review
SUBJECT: First claim on a migrated project.

Fixture claim.
""".encode())
            self.assertEqual(store_layout._row(conn, 'SELECT claim_relay_id,kind '
                                               'FROM verification_requests'),
                             (claim.relay_id, 'implementation'))
            self.assertEqual(store_layout._row(conn, 'SELECT chain_id,kind FROM authority_events '
                                               "WHERE kind='claim-recorded'"),
                             (data['first_chain'], 'claim-recorded'))

    def _cutover_route(self, turns, project):
        def observe(conns):
            try:
                return store_layout.route(conns['catalogue'], project_id=project).state
            except store_layout.RouteUnavailable as error:
                return error.cause
        return turns.run(store_steps.Declared('read', {}), observe)

    def _cutover_holds(self, turns, job_id):
        return turns.run(store_steps.Declared('read', {}), lambda conns:
                         store_layout.holds_of(conns['catalogue'], job_id))

    def _undo_fixture(self, label, *, paired=False):
        migrate, root, turns, legacy, job_id = self._cutover_fixture(label, paired=paired)
        _, data = self.checkpoint(root, job_id)
        legacy_before = {Path(item['path']): self._undo_files(Path(item['path']))
                         for item in data['roots']}
        run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
        return migrate, root, turns, legacy, job_id, data['project_id'], legacy_before

    @staticmethod
    def _undo_files(root):
        return {path.relative_to(root): (path.stat().st_mode, None if path.is_dir() else path.read_bytes())
                for path in root.rglob('*')}

    class _QueueBlocked(Exception):
        def __init__(self, items):
            self.items = items

    @staticmethod
    def _undo_queue(catalogue_conn, project_id, undo_job_id, *, now_ms):
        return None

    def _undo_call(self, migrate, root, turns, job_id, queue_step=None):
        return migrate.undo(root, turns, job_id,
                            queue_step=self._undo_queue if queue_step is None else queue_step,
                            blocked_error=self._QueueBlocked, now_ms=NOW_MS + 2)

    def _undo_native_relay(self, turns, project):
        def native(conns):
            db = conns[project]
            with closing(db.execute("SELECT * FROM relays ORDER BY handle LIMIT 1")) as rows:
                columns = [field[0] for field in rows.description]
                value = dict(zip(columns, rows.fetchone(), strict=True))
            value.update(id=str(uuid.uuid4()), handle=100, created_at=NOW_MS + 2)
            db.execute('INSERT INTO relays VALUES (' + ','.join('?' for _ in columns) + ')',
                       tuple(value.values())).close()
        turns.run(store_steps.Declared(None, {project: 'written'}), native)

    def _undo_route_state(self, turns, project):
        return turns.run(store_steps.Declared('read', {}), lambda c: store_layout._row(
            c['catalogue'], 'SELECT state, held_by_job FROM project_routes WHERE project_id=?', (project,)))

    def _unmark_fixture(self, label, shape='marked'):
        from relay_engine import store_backup

        migrate = self.producer('unmark_after_restore')
        call = migrate.unmark_after_restore
        migrate, root, turns, _, old_job = self._cutover_fixture(label, paired=True)
        _, data = self.checkpoint(root, old_job)
        paths = tuple(Path(item['path']) for item in data['roots'])
        preimages = [self._undo_files(path / '.engine') for path in paths]
        advance = store_steps.advance_marker
        if shape == 'marked':
            run_cutover(migrate, root, turns, old_job, NOW_MS + 1)
        else:
            def stop_second(journal, target, preimage):
                if target.root_index == 0:
                    return advance(journal, target, preimage)
                if shape in ('unfinished', 'placed'):
                    while True:
                        step = store_steps.write_marker_intent(journal, target, preimage)
                        store_steps.resume_marker(journal, step, target)
                        if step.step == ('marker-place' if shape == 'placed' else 'marker-aside'):
                            break
                raise InterruptedCopy()
            with mock.patch.object(store_steps, 'advance_marker', side_effect=stop_second):
                with self.assertRaises(InterruptedCopy):
                    run_cutover(migrate, root, turns, old_job, NOW_MS + 1)
        backup, = (root / 'backups').glob('*-before-move')
        store_layout.catalogue_path(root).unlink()
        shutil.rmtree(root / 'projects')
        report = store_backup.restore(root, backup, self._unmark_job_id(), serving_stopped=True,
                                      confirm=True, now_ms=NOW_MS + 2)
        current = store_steps.DirectTurns(root)
        confirmation = migrate.UnmarkConfirmation(old_job, data['project_name'], report.new_store_id,
                                                   'not-found', None)
        job = self._unmark_job_id()
        return call, root, current, confirmation, job, data['project_id'], paths, preimages

    @staticmethod
    def _unmark_job_id():
        from relay_engine import submit
        return submit.new_uuid7(NOW_MS + 2)

    @staticmethod
    def _unmark_run(fixture):
        call, root, turns, confirmation, job, *_ = fixture
        return call(root, turns, confirmation, job, NOW_MS + 3)

    @staticmethod
    def _unmark_inventory(path):
        return {member.relative_to(path): (member.lstat().st_ino, member.lstat().st_mode,
                                           None if member.is_dir() else member.read_bytes())
                for member in (path, *path.rglob('*'))}

    def _assert_unmarked(self, fixture):
        _, _, turns, _, job, _, paths, preimages = fixture
        for path, preimage in zip(paths, preimages, strict=True):
            self.assertEqual(self._undo_files(path / '.engine'), preimage)
            self.assertFalse((path / '.engine.migrated-to-v3').exists())
        self.assertFalse(self._cutover_holds(turns, job))

    def _unmark_cut(self, step, operation, *, after_receipt=False):
        receipt = store_steps.Journal.receipt
        effect = store_steps._marker_effect
        hit = False
        if after_receipt:
            def cut(j, ident, observed):
                nonlocal hit
                result = receipt(j, ident, observed)
                row = store_layout._row(j._conn, 'SELECT step FROM intents WHERE id=?', (ident,))
                if not hit and row == (step,):
                    hit = True
                    raise InterruptedCopy()
                return result
            patch = mock.patch.object(store_steps.Journal, 'receipt', cut)
        else:
            def cut(root, fd, intent):
                nonlocal hit
                result = effect(root, fd, intent)
                if not hit and intent.step == step:
                    hit = True
                    raise InterruptedCopy()
                return result
            patch = mock.patch.object(store_steps, '_marker_effect', side_effect=cut)
        with patch, self.assertRaises(InterruptedCopy):
            operation()
        self.assertTrue(hit)

    def test_unmark_root_controls(self):
        from dataclasses import replace
        for case in ('unconfirmed', 'wrong-project', 'changed-marker', 'missing-preimage', 'intact'):
            with self.subTest(case=case):
                f = self._unmark_fixture(case)
                call, root, turns, confirmation, job, _, paths, _ = f
                if case == 'changed-marker':
                    (paths[0] / '.engine' / 'MIGRATED.md').chmod(0o600) if (
                        paths[0] / '.engine' / 'MIGRATED.md').exists() else (
                        paths[0] / '.engine').chmod(0o700)
                if case == 'missing-preimage':
                    old = root / 'migrations' / confirmation.job_id / 'originals/0/manifest.json'
                    old.unlink()
                before = [self._unmark_inventory(path) for path in paths]
                if case in ('unconfirmed', 'wrong-project'):
                    value = None if case == 'unconfirmed' else replace(confirmation, project_name='different')
                    out = call(root, turns, value, job, NOW_MS + 3)
                    self.assertTrue(out.lapsed)
                elif case == 'changed-marker':
                    with self.assertRaises(store_steps.StepStateUnknown):
                        self._unmark_run(f)
                elif case == 'missing-preimage':
                    self.assertTrue(self._unmark_run(f).lapsed)
                else:
                    self.assertFalse(self._unmark_run(f).lapsed)
                    self._assert_unmarked(f)
                    continue
                self.assertEqual([self._unmark_inventory(path) for path in paths], before)
                self.assertFalse(self._cutover_holds(turns, job))

    def test_unmark_confirmation_binding(self):
        from relay_engine import store_backup
        for switch in ('restore', 'route'):
            with self.subTest(switch=switch):
                f = self._unmark_fixture('binding-' + switch)
                call, root, turns, confirmation, job, project, paths, _ = f
                old = [self._unmark_inventory(path) for path in paths]
                if switch == 'restore':
                    backup, = (root / 'backups').glob('*-before-move')
                    report = store_backup.restore(root, backup, self._unmark_job_id(),
                                                  serving_stopped=True, confirm=True,
                                                  now_ms=NOW_MS + 3)
                    self.assertNotEqual(report.new_store_id, confirmation.store_id)
                else:
                    other = self._unmark_job_id()
                    turns.run(store_steps.Declared('written', {}), lambda conns:
                              store_layout.reserve_project(conns['catalogue'], project,
                                  confirmation.project_name, NOW_MS + 3, held_by_job=other))
                result = call(root, turns, confirmation, job, NOW_MS + 4)
                self.assertTrue(result.lapsed)
                if switch == 'restore':
                    self.assertEqual(result.store_id, report.new_store_id)
                else:
                    self.assertEqual((result.route_state, result.owner_job), ('creating', other))
                self.assertFalse(self._cutover_holds(turns, job))
                self.assertEqual([self._unmark_inventory(path) for path in paths], old)

    def test_unmark_vs_new_job(self):
        f = self._unmark_fixture('new-job')
        _, _, turns, _, job, project, paths, _ = f
        other = self._unmark_job_id()
        scope = store_layout.project_scope(project)
        def take(conns):
            store_layout.take_holds(conns['catalogue'], other, 'cutover', [scope], NOW_MS + 3)
        turns.run(store_steps.Declared('written', {}), take)
        before = [self._unmark_inventory(path) for path in paths]
        self.assertTrue(self._unmark_run(f).lapsed)
        self.assertEqual([self._unmark_inventory(path) for path in paths], before)
        self.assertFalse(self._cutover_holds(turns, job))
        def release(conns):
            store_layout.release_holds(conns['catalogue'], other)
        turns.run(store_steps.Declared('written', {}), release)
        f = self._unmark_fixture('lost-hold')
        self._unmark_cut('inverse-unplace', lambda: self._unmark_run(f), after_receipt=True)
        _, _, turns, _, job, _, paths, _ = f
        before = [self._unmark_inventory(path) for path in paths]
        turns.run(store_steps.Declared('written', {}), lambda conns:
                  store_layout.release_holds(conns['catalogue'], job))
        with self.assertRaises(self.producer('unmark').HoldMissing):
            self._unmark_run(f)
        self.assertEqual([self._unmark_inventory(path) for path in paths], before)

    def test_unmark_shared_root_interleave(self):
        f = self._unmark_fixture('shared-root')
        paths = f[-2]
        marker = paths[1] / '.engine'
        other = paths[1] / 'external-marker'
        take = store_layout.take_holds
        expected = []
        def interleave(cat, job_id, kind, scopes, since):
            from relay_engine.tests.test_store_steps import move_marker_fixture
            move_marker_fixture(marker, other)
            shutil.copytree(other, marker)
            expected.extend(self._unmark_inventory(path) for path in paths)
            return take(cat, job_id, kind, scopes, since)
        with mock.patch.object(store_layout, 'take_holds', side_effect=interleave):
            with self.assertRaises(store_steps.StepStateUnknown):
                self._unmark_run(f)
        self.assertEqual([self._unmark_inventory(path) for path in paths], expected)

    def test_unmark_partial_resume(self):
        f = self._unmark_fixture('partial')
        paths = f[-2]
        self._unmark_cut('dispose-clear', lambda: self._unmark_run(f), after_receipt=True)
        first = self._unmark_inventory(paths[0])
        engine = paths[0] / '.engine'
        original = engine.stat().st_mode & 0o777
        engine.chmod(original ^ 0o100)
        second = self._unmark_inventory(paths[1])
        with self.assertRaises(store_steps.StepStateUnknown):
            self._unmark_run(f)
        self.assertEqual(self._unmark_inventory(paths[1]), second)
        engine.chmod(original)
        self.assertFalse(self._unmark_run(f).lapsed)
        self.assertEqual(self._unmark_inventory(paths[0]), first)
        self._assert_unmarked(f)

    def test_unmark_crash_between_inverse_steps(self):
        f = self._unmark_fixture('between-steps')
        self._unmark_cut('inverse-unplace', lambda: self._unmark_run(f), after_receipt=True)
        _, _, turns, _, job, _, paths, _ = f
        self.assertTrue(self._cutover_holds(turns, job))
        self.assertFalse((paths[0] / '.engine').exists())
        self.assertTrue((paths[1] / '.engine.migrated-to-v3').exists())
        self.assertFalse(self._unmark_run(f).lapsed)
        self._assert_unmarked(f)

    def test_unmark_crash_effect_before_receipt(self):
        f = self._unmark_fixture('before-receipt')
        _, root, _, confirmation, _, _, paths, _ = f
        old_job = root / 'migrations' / confirmation.job_id
        before = self._unmark_inventory(old_job)
        self._unmark_cut('inverse-restore', lambda: self._unmark_run(f))
        inode = (paths[0] / '.engine').stat().st_ino
        self.assertEqual(self._unmark_inventory(old_job), before)
        self.assertFalse(self._unmark_run(f).lapsed)
        self.assertEqual((paths[0] / '.engine').stat().st_ino, inode)
        self.assertEqual(self._unmark_inventory(old_job), before)
        self._assert_unmarked(f)

    def test_unmark_one_of_two_marked(self):
        f = self._unmark_fixture('one-of-two', 'none')
        _, _, turns, _, job, project, paths, preimages = f
        untouched = self._unmark_inventory(paths[1])
        take = store_layout.take_holds
        observed = []
        def note(cat, owner, kind, scopes, since):
            if owner == job:
                observed.extend(scopes)
            return take(cat, owner, kind, scopes, since)
        with mock.patch.object(store_layout, 'take_holds', side_effect=note):
            self.assertFalse(self._unmark_run(f).lapsed)
        self.assertEqual(len(observed), 2)
        self.assertIn(store_layout.project_scope(project), observed)
        self.assertEqual(self._undo_files(paths[0] / '.engine'), preimages[0])
        self.assertEqual(self._unmark_inventory(paths[1]), untouched)
        self.assertFalse(self._cutover_holds(turns, job))

    def test_unmark_refuses_unfinished_forward(self):
        f = self._unmark_fixture('unfinished', 'unfinished')
        _, _, turns, _, job, _, paths, _ = f
        before = [self._unmark_inventory(path) for path in paths]
        with mock.patch.object(store_layout, 'take_holds', wraps=store_layout.take_holds) as take:
            result = self._unmark_run(f)
        self.assertTrue(result.lapsed)
        self.assertIn(str(paths[1]), result.detail)
        take.assert_not_called()
        self.assertFalse(self._cutover_holds(turns, job))
        self.assertEqual([self._unmark_inventory(path) for path in paths], before)

    def test_unmark_validation_refusal_after_unlock_keeps_hold(self):
        for after_intent in (False, True):
            with self.subTest(after_intent=after_intent):
                f = self._unmark_fixture(f'validation-hold-{after_intent}')
                _, root, turns, _, job, _, paths, _ = f
                if after_intent:
                    effect = store_steps._marker_effect

                    def interrupt(root, fd, intent):
                        if intent.step == 'inverse-unlock':
                            raise InterruptedCopy()
                        return effect(root, fd, intent)

                    with mock.patch.object(store_steps, '_marker_effect', interrupt):
                        with self.assertRaises(InterruptedCopy):
                            self._unmark_run(f)
                    self.assertTrue(self._cutover_holds(turns, job))
                    with closing(store_steps.open_journal(root / 'migrations' / job)) as journal:
                        intent, = journal.pending()
                        self.assertEqual(intent.step, 'inverse-unlock')
                engine = paths[1] / '.engine'
                engine.chmod(0o700)
                before = [self._unmark_inventory(path) for path in paths]
                with self.assertRaises(store_steps.StepStateUnknown):
                    self._unmark_run(f)
                self.assertEqual(bool(self._cutover_holds(turns, job)), after_intent)
                self.assertEqual([self._unmark_inventory(path) for path in paths], before)

    def test_unmark_refuses_placed_but_unlocked_forward(self):
        f = self._unmark_fixture('placed-not-locked', 'placed')
        _, _, turns, _, job, _, paths, _ = f
        self.assertEqual((paths[1] / '.engine').stat().st_mode & 0o777, 0o700)
        before = [self._unmark_inventory(path) for path in paths]
        with mock.patch.object(store_layout, 'take_holds', wraps=store_layout.take_holds) as take:
            result = self._unmark_run(f)
        self.assertTrue(result.lapsed)
        self.assertIn(str(paths[1]), result.detail)
        take.assert_not_called()
        self.assertFalse(self._cutover_holds(turns, job))
        self.assertEqual([self._unmark_inventory(path) for path in paths], before)

    def test_unmark_validates_every_root_before_any_effect(self):
        for change in ('inode', 'sibling'):
            with self.subTest(change=change):
                f = self._unmark_fixture('validate-' + change)
                _, root, _, confirmation, _, _, paths, _ = f
                if change == 'inode':
                    marker = paths[1] / '.engine'
                    other = paths[1] / 'superseded-marker'
                    from relay_engine.tests.test_store_steps import move_marker_fixture
                    move_marker_fixture(marker, other)
                    shutil.copytree(other, marker)
                else:
                    import json
                    with closing(store_steps.open_journal(root / 'migrations' / confirmation.job_id)) as j:
                        row = store_layout._row(j._conn,
                            "SELECT target FROM intents WHERE step='marker-place' ORDER BY id DESC LIMIT 1")
                        (paths[1] / json.loads(row[0])['slots']['sibling']).mkdir()
                before = [self._unmark_inventory(path) for path in paths]
                with self.assertRaises(store_steps.StepStateUnknown):
                    self._unmark_run(f)
                self.assertEqual([self._unmark_inventory(path) for path in paths], before)

    def _cutover_round_trip_without_marker_folder(self, missing, kept, mode):
        migrate, root, turns, legacy, job_id = self._cutover_fixture(
            f'cutover-no-{missing}', marker_folders=(kept,))
        engine = legacy / '.engine'
        parked = legacy / '.engine.migrated-to-v3'
        before = self._undo_files(legacy)
        original = engine.stat()
        self.assertFalse((engine / missing).exists())

        run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
        self.assertTrue((engine / missing).is_dir())
        self.assertEqual((engine / missing).stat().st_mode & 0o777, mode)
        self.assertEqual(list((engine / missing).iterdir()), [])
        self.assertEqual((engine / kept / 'fixture.implementer' / 'fixture.txt').read_bytes(),
                         b'retained marker payload')
        self.assertFalse((parked / missing).exists())
        preimage, _ = store_steps._marker_preimage(self.job_path(root, job_id) / 'originals' / '0')
        self.assertNotIn(missing, {row['path'] for row in preimage})
        self.assertEqual(parked.stat().st_ino, original.st_ino)

        restored = self._undo_call(migrate, root, turns, job_id)
        self.assertEqual(tuple(restored.restored_roots), (legacy,))
        self.assertEqual(self._undo_files(legacy), before)
        self.assertEqual((engine.stat().st_dev, engine.stat().st_ino),
                         (original.st_dev, original.st_ino))

    def test_cutover_root_without_drafts(self):
        self._cutover_round_trip_without_marker_folder('drafts', 'seats', 0o700)

    def test_cutover_root_without_seats(self):
        self._cutover_round_trip_without_marker_folder('seats', 'drafts', 0o500)

    def test_marker_source_not_a_directory_refuses(self):
        for name in ('drafts', 'seats'):
            with self.subTest(name=name):
                migrate, root, turns, legacy, job_id = self._cutover_fixture(
                    f'cutover-malformed-{name}', paired=True)
                second = legacy.with_name('second-root')
                malformed = second / '.engine' / name
                malformed.rmdir()
                malformed.write_bytes(b'not a directory')
                job = self.job_path(root, job_id)
                staging = job / 'staging' / 'ledger.sqlite3'
                staging_before = staging.read_bytes(), staging.stat().st_ino
                project = self.checkpoint(root, job_id)[1]['project_id']
                before_journal = self._migration_journal_rows(root, job_id)
                before = {path: (self._undo_files(path), (path / '.engine').stat().st_ino)
                          for path in (legacy, second)}

                with self.assertRaises(migrate.NotQuiet) as refused:
                    run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
                self.assertTrue(staging.is_file(), 'staging ledger moved on refusal')
                self.assertEqual((staging.read_bytes(), staging.stat().st_ino), staging_before)
                self.assertFalse(store_layout.ledger_path(root, project).exists())
                self.assertIn(f'marker source entry is not a directory: {malformed}', str(refused.exception))
                self.assertEqual(self._migration_journal_rows(root, job_id), before_journal)
                self.assertFalse(self._cutover_holds(turns, job_id))
                self.assertEqual({path: (self._undo_files(path), (path / '.engine').stat().st_ino)
                                  for path in (legacy, second)}, before)

    def test_undo_restores_roots(self):
        migrate, root, turns, legacy, job_id, project, preimage = self._undo_fixture(
            'undo-clean', paired=True)
        result = self._undo_call(migrate, root, turns, job_id)
        self.assertEqual(len(preimage), 2)
        self.assertEqual(set(result.restored_roots), set(preimage))
        self.assertEqual({path: self._undo_files(path) for path in preimage}, preimage)
        self.assertEqual(self._undo_route_state(turns, project), ('creating', job_id))
        self.assertFalse(self._cutover_holds(turns, job_id))
        self.assertFalse(store_layout.ledger_path(root, project).exists())
        self.assertTrue((self.job_path(root, job_id) / 'undone' / 'ledger.sqlite3').is_file())
        self.assertEqual(self.checkpoint(root, job_id)[0], 'undo')
        self._undo_call(migrate, root, turns, job_id)
        self.assertEqual({path: self._undo_files(path) for path in preimage}, preimage)

        migrate, root, turns, legacy, job_id, project, _ = self._undo_fixture('undo-native')
        self._undo_native_relay(turns, project)
        before = self._undo_files(legacy), self._undo_files(root / 'projects')
        with self.assertRaises(migrate.UndoRefused):
            self._undo_call(migrate, root, turns, job_id)
        self.assertEqual((self._undo_files(legacy), self._undo_files(root / 'projects')), before)
        self.assertEqual(self._undo_route_state(turns, project), ('active', job_id))
        self.assertFalse(self._cutover_holds(turns, job_id))

    def test_undo_queue_step(self):
        migrate, root, turns, legacy, job_id, project, _ = self._undo_fixture('undo-queue')
        calls = []
        connections = []
        change_route = store_layout.return_to_creating
        items = ('pending-cross-project-item',)
        before = self._undo_files(legacy), self._undo_files(root / 'projects')

        def queue_step(catalogue_conn, project_id, undo_job_id, *, now_ms):
            self.assertTrue(catalogue_conn.in_transaction)
            self.assertEqual(store_layout._row(catalogue_conn,
                'SELECT state FROM project_routes WHERE project_id=?', (project_id,)), ('active',))
            calls.append((project_id, undo_job_id, now_ms))
            connections.append(catalogue_conn)
            if len(calls) == 1:
                catalogue_conn.execute('UPDATE project_routes SET created_at=0 WHERE project_id=?',
                                       (project_id,)).close()
                raise self._QueueBlocked(items)
            self.assertNotEqual(store_layout._row(catalogue_conn,
                'SELECT created_at FROM project_routes WHERE project_id=?', (project_id,)), (0,))

        with self.assertRaises(migrate.UndoRefused) as refused:
            self._undo_call(migrate, root, turns, job_id, queue_step)
        self.assertEqual(refused.exception.items, items)
        self.assertEqual(calls, [(project, job_id, NOW_MS + 2)])
        self.assertEqual((self._undo_files(legacy), self._undo_files(root / 'projects')), before)
        self.assertEqual(self._undo_route_state(turns, project), ('active', job_id))
        self.assertFalse(self._cutover_holds(turns, job_id))
        def verify_transition(catalogue_conn, project_id, undo_job_id):
            self.assertIs(catalogue_conn, connections[-1])
            self.assertTrue(catalogue_conn.in_transaction)
            change_route(catalogue_conn, project_id, undo_job_id)

        with mock.patch.object(store_layout, 'return_to_creating', verify_transition):
            self._undo_call(migrate, root, turns, job_id, queue_step)
            self._undo_call(migrate, root, turns, job_id, queue_step)
        self.assertEqual(calls, [(project, job_id, NOW_MS + 2)] * 2)

    def test_undo_submit_ordering(self):
        for before_step in (True, False):
            with self.subTest(before_step=before_step):
                migrate, root, turns, legacy, job_id, project, _ = self._undo_fixture(
                    'undo-submit-' + str(before_step))
                if before_step:
                    self._undo_native_relay(turns, project)
                    with self.assertRaises(migrate.UndoRefused):
                        self._undo_call(migrate, root, turns, job_id)
                    self.assertNotIn(project, turns.fenced_projects)
                    continue
                prepare = store_steps.prepare_database
                observed = []

                def after_route(path):
                    self.assertTrue(path.is_file())
                    with self.assertRaises(store_layout.RouteUnavailable) as refused:
                        self._undo_native_relay(turns, project)
                    observed.append(refused.exception.cause)
                    return prepare(path)

                with mock.patch.object(store_steps, 'prepare_database', after_route):
                    self._undo_call(migrate, root, turns, job_id)
                self.assertEqual(observed, ['fenced'])

    def _undo_recutover(self, migrate, root, legacy):
        # Restart builds the served set from active routes, before the same ID is cut over again.
        turns = store_steps.DirectTurns(root)
        second = migrate.start(root, turns, migrate.MigrationManifest('takeover', 'fixture', (legacy,)),
                               NOW_MS + 10)
        self.quiet(migrate, root, turns, second)
        migrate.copy(root, turns, second)
        self.assertFalse(migrate.decide(root, turns, second, {'fixture': 'running'}).unresolved())
        run_cutover(migrate, root, turns, second, NOW_MS + 11)
        return turns, second

    def test_old_batch_after_recutover(self):
        migrate, root, turns, legacy, job_id, project, _ = self._undo_fixture('undo-epoch')
        select = 'SELECT position,epoch FROM queue_highwaters WHERE project_id=? AND source=?'
        args = (project, 'question')
        turns.run(store_steps.Declared('written', {}), lambda c: c['catalogue'].execute(
            'INSERT INTO queue_highwaters VALUES (?,?,0,0,NULL)', args).close())
        old = turns.run(store_steps.Declared('read', {}),
                        lambda c: store_layout._row(c['catalogue'], select, args))

        def queue_step(catalogue_conn, project_id, undo_job_id, *, now_ms):
            self.assertTrue(catalogue_conn.in_transaction)
            self.assertEqual((project_id, undo_job_id, now_ms), (project, job_id, NOW_MS + 2))
            catalogue_conn.execute('UPDATE queue_highwaters SET epoch=epoch+1 WHERE project_id=?',
                                   (project_id,)).close()

        self._undo_call(migrate, root, turns, job_id, queue_step)
        turns, second = self._undo_recutover(migrate, root, legacy)
        self.assertEqual(self._undo_route_state(turns, project), ('active', second))
        new = turns.run(store_steps.Declared('read', {}),
                        lambda c: store_layout._row(c['catalogue'], select, args))
        self.assertEqual((old, new), ((0, 0), (0, 1)))
        self.assertNotEqual(old, new)

    def test_undone_route_is_inert(self):
        from relay_engine import store_create

        migrate, root, turns, legacy, job_id, project, _ = self._undo_fixture('undo-inert')
        self._undo_call(migrate, root, turns, job_id)
        with self.assertRaises(store_create.CreationHeld):
            store_create.finish_creation(turns, project)
        with self.assertRaises(store_create.CreationHeld):
            store_create.create_project(turns, 'fixture', now_ms=NOW_MS + 3)
        self.assertFalse(store_layout.ledger_path(root, project).exists())
        self.assertEqual(self._undo_route_state(turns, project), ('creating', job_id))
        turns, second = self._undo_recutover(migrate, root, legacy)
        self.assertEqual(self._undo_route_state(turns, project), ('active', second))
        self.assertEqual(self.checkpoint(root, second)[1]['project_id'], project)


    def test_undo_resumes_after_each_durable_effect(self):
        for boundary in ('undo-route', 'undo-prepare', 'move', 'inverse-restore', 'undo-release'):
            with self.subTest(boundary=boundary):
                migrate, root, turns, legacy, job_id, project, preimage = self._undo_fixture(
                    'undo-resume-' + boundary)
                calls = []

                def queue_step(catalogue_conn, project_id, undo_job_id, *, now_ms):
                    calls.append((project_id, undo_job_id, now_ms))

                real_receipt = store_steps.Journal.receipt
                seen = []

                def interrupted(journal, ident, observed):
                    step = store_layout._row(journal._conn, 'SELECT step FROM intents WHERE id=?',
                                             (ident,))[0]
                    if step == boundary:
                        seen.append(ident)
                        raise InterruptedCopy(boundary)
                    return real_receipt(journal, ident, observed)

                with mock.patch.object(store_steps.Journal, 'receipt', interrupted):
                    with self.assertRaisesRegex(InterruptedCopy, boundary):
                        self._undo_call(migrate, root, turns, job_id, queue_step)
                self.assertEqual(len(seen), 1)
                self.assertEqual(self._undo_route_state(turns, project), ('creating', job_id))
                self.assertIn(project, turns.fenced_projects)
                self.assertEqual(bool(self._cutover_holds(turns, job_id)), boundary != 'undo-release')
                self._undo_call(migrate, root, turns, job_id, queue_step)
                self.assertEqual(calls, [(project, job_id, NOW_MS + 2)])
                self.assertEqual({path: self._undo_files(path) for path in preimage}, preimage)
                self.assertEqual(self.checkpoint(root, job_id)[0], 'undo')
                with closing(store_steps.open_journal(self.job_path(root, job_id))) as journal:
                    self.assertEqual(journal.pending(), [])

    def test_undo_resumes_refusal_receipt(self):
        migrate, root, turns, legacy, job_id, project, _ = self._undo_fixture('undo-refusal-resume')

        def blocked(catalogue_conn, project_id, undo_job_id, *, now_ms):
            raise self._QueueBlocked(('pending',))

        with mock.patch.object(store_steps.Journal, 'receipt', side_effect=InterruptedCopy):
            with self.assertRaises(InterruptedCopy):
                self._undo_call(migrate, root, turns, job_id, blocked)
        self.assertEqual(self._undo_route_state(turns, project), ('active', job_id))
        with closing(store_steps.open_journal(self.job_path(root, job_id))) as journal:
            pending, = [intent for intent in journal.pending() if intent.step == 'undo-refuse']
            self.assertEqual(pending.target['items'], ['pending'])
        self._undo_call(migrate, root, turns, job_id)
        with closing(store_steps.open_journal(self.job_path(root, job_id))) as journal:
            self.assertEqual(journal.pending(), [])
            self.assertEqual(journal.last_checkpoint()[0], 'undo')

    def test_first_v3_write_ignores_imports_but_observes_slips_and_claims(self):
        migrate = self.producer('first_v3_write')
        with closing(sqlite3.connect(':memory:')) as ledger:
            ledger.executescript('''
                CREATE TABLE relays(id TEXT);
                CREATE TABLE imported_relays(relay_id TEXT);
                CREATE TABLE slips(id TEXT);
                CREATE TABLE verification_requests(claim_relay_id TEXT);
                INSERT INTO relays VALUES ('imported');
                INSERT INTO imported_relays VALUES ('imported');
            ''').close()
            self.assertIsNone(migrate.first_v3_write(ledger))
            for kind, table in (('slip', 'slips'), ('claim', 'verification_requests'), ('relay', 'relays')):
                with self.subTest(kind=kind):
                    ledger.execute('SAVEPOINT test_write').close()
                    ledger.execute(f'INSERT INTO {table} VALUES (?)', ('native',)).close()
                    self.assertEqual(migrate.first_v3_write(ledger), kind)
                    ledger.execute('ROLLBACK TO test_write').close()
                    ledger.execute('RELEASE test_write').close()


    def test_cutover_boundaries(self):
        from relay_engine import store_backup

        for label, owner, method in (
            ('hold', store_backup, 'backup'),
            ('reserve', store_layout, 'reserve_project'),
            ('move', store_steps, '_rename'),
            ('marker', store_steps, '_marker_effect'),
            ('activate', store_layout, 'activate_project'),
            ('release', store_layout, 'release_holds'),
            ('receipt', store_steps.Journal, 'checkpoint'),
        ):
            with self.subTest(boundary=label):
                migrate, root, turns, legacy, job_id = self._cutover_fixture('boundary-' + label)
                _, data = self.checkpoint(root, job_id)
                project = data['project_id']
                original = getattr(owner, method)
                calls = []
                seen = []
                original_run = turns.run

                def watch(*args, **kwargs):
                    result = original_run(*args, **kwargs)
                    seen.append(original_run(store_steps.Declared('read', {}), lambda c:
                        store_layout._row(c['catalogue'],
                            'SELECT state FROM project_routes WHERE project_id=?', (project,))))
                    return result

                def crash(*args, **kwargs):
                    if label == 'marker' and args[2].step != 'marker-place':
                        return original(*args, **kwargs)
                    calls.append(label)
                    if label != 'receipt':
                        original(*args, **kwargs)
                    raise InterruptedCopy(label)

                with mock.patch.object(turns, 'run', watch), mock.patch.object(owner, method, crash):
                    with self.assertRaisesRegex(InterruptedCopy, label):
                        run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
                self.assertEqual(calls, [label])
                route = self._cutover_route(turns, project)
                if label in ('hold', 'reserve', 'move', 'marker', 'activate') and route != 'active':
                    self.assertIn(route, ('not-found', 'creating'))
                if label == 'move':
                    self.assertEqual(route, 'creating')
                    self.assertTrue(store_layout.ledger_path(root, project).is_file())
                if label == 'marker':
                    self.assertEqual(route, 'creating')
                    self.assertTrue((legacy / '.engine.migrated-to-v3').is_dir())
                if label == 'receipt':
                    self.assertEqual(route, 'active')
                run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
                run_cutover(migrate, root, turns, job_id, NOW_MS + 2)
                self.assertEqual(self._cutover_route(turns, project), 'active')
                self.assertEqual(self.checkpoint(root, job_id)[0], 'cutover')
                self.assertFalse(self._cutover_holds(turns, job_id))
                self.assertEqual((legacy / '.engine' / 'daemon.json').read_bytes(),
                                 store_steps.MARKER_DAEMON_JSON)
                with closing(store_steps.open_journal(self.job_path(root, job_id))) as journal:
                    self.assertEqual(journal.pending(), [])
                if label in ('hold', 'reserve', 'move', 'marker', 'activate'):
                    self.assertNotIn(('active',), seen)

        migrate, root, turns, legacy, job_id = self._cutover_fixture('boundary-drift')
        drift = legacy / 'relays' / 'first.md'
        drift.write_bytes(b'changed after validation')
        job = self.job_path(root, job_id)
        with self.assertRaisesRegex(migrate.NotQuiet, 'first.md'):
            run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
        self.assertFalse((job / 'originals').exists())
        self.assertFalse((legacy / '.engine.migrated-to-v3').exists())

    def _open_restore_journal(self, root):
        restore_job = PRIOR_JOB
        folder = store_steps.recovery_dir(root, restore_job)
        with closing(store_steps.open_journal(folder, create=True)) as journal:
            journal.checkpoint('restore-start', {'job_id': restore_job, 'mode': 'readable',
                                                 'store_id': PRIOR_STORE})
        return restore_job, folder

    def _migration_journal_rows(self, root, job_id):
        with closing(store_steps.open_journal(self.job_path(root, job_id))) as journal:
            result = []
            for statement in ('SELECT * FROM checkpoints ORDER BY id',
                              'SELECT * FROM intents ORDER BY id',
                              'SELECT * FROM receipts ORDER BY intent_id'):
                with closing(journal._conn.execute(statement)) as rows:
                    result.append(rows.fetchall())
            return result

    def _assert_open_restore(self, migrate, restore_job, action):
        with self.assertRaises(migrate.RestoreOpen) as caught:
            action()
        self.assertIsInstance(caught.exception, ValueError)
        self.assertEqual(caught.exception.job_id, restore_job)
        self.assertIn(restore_job, str(caught.exception))
        self.assertIn('this job is not finished: restart the engine to finish it, or '
                      'abandon it if it has stopped for you', str(caught.exception))

    def test_cutover_refuses_open_restore(self):
        migrate, root, turns, _, job_id = self._cutover_fixture('open-restore-cutover')
        restore_job, folder = self._open_restore_journal(root)
        self.assertEqual(store_backup.open_restores(root), (restore_job,))
        before = self._migration_journal_rows(root, job_id)
        action = lambda: run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
        self._assert_open_restore(migrate, restore_job, action)
        self.assertFalse(self._cutover_holds(turns, job_id))
        self.assertEqual(self._migration_journal_rows(root, job_id), before)

        with closing(store_steps.open_journal(folder)) as journal:
            journal.checkpoint('restore-done', True)
        self.assertEqual(store_backup.open_restores(root), ())
        action()
        self.assertEqual(self.checkpoint(root, job_id)[0], 'cutover')

    def test_undo_refuses_open_restore(self):
        migrate, root, turns, _, job_id, project, _ = self._undo_fixture('open-restore-undo')
        restore_job, folder = self._open_restore_journal(root)
        self.assertEqual(store_backup.open_restores(root), (restore_job,))
        before = self._migration_journal_rows(root, job_id)
        action = lambda: self._undo_call(migrate, root, turns, job_id)
        self._assert_open_restore(migrate, restore_job, action)
        self.assertEqual(self._migration_journal_rows(root, job_id), before)
        self.assertFalse(self._cutover_holds(turns, job_id))
        self.assertEqual(self._cutover_route(turns, project), 'active')

        with closing(store_steps.open_journal(folder)) as journal:
            journal.checkpoint('restore-done', True)
        self.assertEqual(store_backup.open_restores(root), ())
        action()
        self.assertEqual(self.checkpoint(root, job_id)[0], 'undo')

    def test_cutover_undo_take_jobs_lock(self):
        for name in ('cutover', 'undo'):
            with self.subTest(name=name):
                if name == 'cutover':
                    migrate, root, turns, _, job_id = self._cutover_fixture('jobs-lock-cutover')
                    action = lambda: run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
                else:
                    migrate, root, turns, _, job_id, _, _ = self._undo_fixture('jobs-lock-undo')
                    action = lambda: self._undo_call(migrate, root, turns, job_id)

                before = self._migration_journal_rows(root, job_id)
                real_lock = store_backup.jobs_lock
                with real_lock(root):
                    with mock.patch.object(store_backup, 'jobs_lock',
                                           side_effect=lambda path: real_lock(path, wait_s=0)):
                        with self.assertRaises(store_backup.JobsBusy):
                            action()
                self.assertEqual(self._migration_journal_rows(root, job_id), before)
                self.assertFalse(self._cutover_holds(turns, job_id))

                fault = store_backup.JobsLockError('ENOLCK')
                with mock.patch.object(store_backup, 'jobs_lock', side_effect=fault):
                    with self.assertRaises(store_backup.JobsLockError) as caught:
                        action()
                self.assertIs(caught.exception, fault)
                self.assertEqual(self._migration_journal_rows(root, job_id), before)
                self.assertFalse(self._cutover_holds(turns, job_id))

                restore_job, _ = self._open_restore_journal(root)
                self.assertEqual(store_backup.open_restores(root), (restore_job,))
                turns.run(store_steps.Declared('written', {}), lambda conns:
                          conns['catalogue'].execute('UPDATE catalogue_identity SET store_id=?',
                                                     (PRIOR_STORE,)).close())
                with real_lock(root), mock.patch.object(
                        store_backup, 'jobs_lock', side_effect=lambda path: real_lock(path, wait_s=0)):
                    with self.assertRaises(migrate.JobOrphaned):
                        action()
                self.assertEqual(self._migration_journal_rows(root, job_id), before)
                self.assertFalse(self._cutover_holds(turns, job_id))

    def test_cutover_jobs_lock_is_only_held_in_written_backup_turn(self):
        real_lock = store_backup.jobs_lock
        for case in ('retry', 'fault-probe'):
            with self.subTest(case=case):
                migrate, root, turns, _, job_id = self._cutover_fixture('jobs-lock-' + case)
                if case == 'fault-probe':
                    turns.run(store_steps.Declared('written', {}), lambda c:
                              store_layout.reserve_project(c['catalogue'], PROJECT, 'other', NOW_MS))
                    store_layout.open_ledger(root, PROJECT, create=True).close()

                observed = []
                in_backup = False
                original_backup, original_run = store_backup.backup, turns.run
                original_take = store_backup.take
                retry = False

                def busy():
                    try:
                        with real_lock(root, wait_s=0):
                            return False
                    except store_backup.JobsBusy:
                        return True

                def watch_backup(*args, **kwargs):
                    nonlocal in_backup
                    in_backup = True
                    try:
                        return original_backup(*args, **kwargs)
                    finally:
                        observed.append(('backup-return', busy()))
                        in_backup = False

                def watch_turn(declared, body, **kwargs):
                    if not in_backup:
                        return original_run(declared, body, **kwargs)
                    before = busy()
                    try:
                        return original_run(declared, body, **kwargs)
                    finally:
                        observed.append((declared.catalogue, before, busy()))

                def take(*args, **kwargs):
                    nonlocal retry
                    if case == 'retry' and not retry:
                        retry = True
                        raise store_backup.BackupRefused('present-set-changed', None)
                    return original_take(*args, **kwargs)

                with (mock.patch.object(turns, 'run', watch_turn),
                      mock.patch.object(store_backup, 'backup', watch_backup),
                      mock.patch.object(store_backup, 'take', take)):
                    if case == 'retry':
                        run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
                        tail = [('read', False, False), ('written', True, True)]
                        self.assertEqual(self.checkpoint(root, job_id)[0], 'cutover')
                    else:
                        with self.assertRaises(store_backup.BackupRefused) as caught:
                            run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
                        self.assertEqual((caught.exception.reason, caught.exception.detail),
                                         ('creation-pending', PROJECT))
                        tail = [(None, False, False)]
                self.assertEqual(observed, [
                    ('read', False, False), ('written', True, True), *tail,
                    ('backup-return', False),
                ], 'cutover backup lock must cover only the written turn')

    def test_cutover_discovery_allows_restore_claim(self):
        migrate, root, turns, _, job_id = self._cutover_fixture('restore-during-discovery')
        backup = store_backup.backup(turns, root, 'daily', NOW_MS)
        original_present = store_backup.present_ledgers
        real_lock = store_backup.jobs_lock
        attempted = []

        def start_restore_during_discovery(conn, observed_root):
            if not attempted:
                attempted.append(True)
                # Stop after the real claim's restore-start checkpoint, before
                # staging can change anything under this catalogue read.
                with mock.patch.object(store_backup, '_restore_stage', side_effect=InterruptedCopy):
                    try:
                        with self.assertRaises(InterruptedCopy):
                            store_backup.restore(root, backup.path, PRIOR_JOB, serving_stopped=True,
                                                 confirm=False, now_ms=NOW_MS + 1)
                    except store_backup.RestoreRefused as error:
                        self.fail(f'restore claim during cutover discovery refused: {error.reason}')
            return original_present(conn, observed_root)

        before = self._migration_journal_rows(root, job_id)
        with (mock.patch.object(store_backup, 'present_ledgers', start_restore_during_discovery),
              mock.patch.object(store_backup, 'jobs_lock',
                                side_effect=lambda path: real_lock(path, wait_s=0))):
            self._assert_open_restore(migrate, PRIOR_JOB,
                                      lambda: run_cutover(migrate, root, turns, job_id, NOW_MS + 2))
        self.assertEqual(attempted, [True])
        self.assertEqual(store_backup.open_restores(root), (PRIOR_JOB,))
        self.assertEqual(self._migration_journal_rows(root, job_id), before)
        self.assertFalse(self._cutover_holds(turns, job_id))

    def test_cutover_requires_store_and_hold(self):
        for change in ('store', 'hold'):
            with self.subTest(change=change):
                migrate, root, turns, legacy, job_id = self._cutover_fixture('binding-' + change)
                with mock.patch.object(store_steps, '_rename', side_effect=InterruptedCopy):
                    with self.assertRaises(InterruptedCopy):
                        run_cutover(migrate, root, turns, job_id, NOW_MS + 1)

                def alter(c):
                    conn = c['catalogue']
                    if change == 'store':
                        conn.execute('UPDATE catalogue_identity SET store_id=?', (PRIOR_STORE,)).close()
                    else:
                        store_layout.release_holds(conn, job_id)

                turns.run(store_steps.Declared('written', {}), alter)
                self.assertEqual(bool(self._cutover_holds(turns, job_id)), change == 'store')
                job = self.job_path(root, job_id)
                before = source_snapshot(job), source_snapshot(legacy)
                error = migrate.JobOrphaned if change == 'store' else migrate.HoldMissing
                with self.assertRaises(error):
                    run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
                self.assertEqual((source_snapshot(job), source_snapshot(legacy)), before)
                self.assertEqual(self._cutover_route(turns, self.checkpoint(root, job_id)[1]['project_id']),
                                 'creating')

    def test_cutover_reserve_name_taken(self):
        from relay_engine import store_backup

        for timing in ('before-backup', 'after-backup'):
            with self.subTest(timing=timing):
                migrate, root, turns, legacy, job_id = self._cutover_fixture(timing)
                original = store_backup.backup

                def reserve():
                    turns.run(store_steps.Declared('written', {}), lambda c:
                              store_layout.reserve_project(c['catalogue'], PROJECT, 'fixture', NOW_MS))

                def interpose(*args, **kwargs):
                    result = original(*args, **kwargs)
                    reserve()
                    return result

                if timing == 'before-backup':
                    reserve()
                with mock.patch.object(store_backup, 'backup',
                                       interpose if timing == 'after-backup' else original):
                    with self.assertRaises(store_layout.NameTaken) as refused:
                        run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
                self.assertEqual((refused.exception.name, refused.exception.holder_project_id),
                                 ('fixture', PROJECT))
                self.assertFalse(self._cutover_holds(turns, job_id))
                self.assertFalse((legacy / '.engine.migrated-to-v3').exists())
                if timing == 'before-backup':
                    self.assertFalse((root / 'backups').exists())
                else:
                    self.assertEqual(store_backup.backup(turns, root, 'daily', NOW_MS + 2).reason, 'daily')
                    with self.assertRaises(store_layout.NameTaken) as again:
                        run_cutover(migrate, root, turns, job_id, NOW_MS + 3)
                    self.assertEqual(str(again.exception), str(refused.exception))
                    self.assertFalse(self._cutover_holds(turns, job_id))

    def test_before_move_backup_then_hold(self):
        from relay_engine import store_backup

        migrate, root, turns, legacy, job_id = self._cutover_fixture('backup-before-hold')
        with mock.patch.object(store_layout, 'reserve_project', side_effect=InterruptedCopy):
            with self.assertRaises(InterruptedCopy):
                run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
        backups = list((root / 'backups').glob('*-before-move'))
        self.assertEqual(len(backups), 1)
        self.assertFalse(list(backups[0].rglob('job.sqlite3')))
        with closing(sqlite3.connect((backups[0] / 'machine.sqlite3').as_uri() + '?mode=ro', uri=True)) as conn:
            for table in ('project_routes', 'maintenance_holds'):
                self.assertEqual(store_layout._row(conn, f'SELECT count(*) FROM {table}'), (0,))
        with self.assertRaises(store_backup.BackupRefused) as refused:
            store_backup.backup(turns, root, 'daily', NOW_MS + 2)
        self.assertEqual(refused.exception.reason, 'maintenance-held')
        self.assertIn(job_id, str(refused.exception))
        run_cutover(migrate, root, turns, job_id, NOW_MS + 2)
        self.assertFalse(self._cutover_holds(turns, job_id))

    def test_takeover_reservation(self):
        project = '01800000-0000-7000-8000-000000000012'
        for change in (None, 'hold', 'owner'):
            with self.subTest(change=change):
                migrate, root, turns, legacy, job_id = self._cutover_fixture(
                    f'takeover-{change}', takeover_project=project)
                if change == 'hold':
                    scope = store_layout.root_scope(ROOT_ID)
                    turns.run(store_steps.Declared('written', {}), lambda c:
                              store_layout.take_holds(c['catalogue'], PRIOR_JOB, 'undo', (scope,), NOW_MS))
                    with self.assertRaises(store_layout.HoldConflict) as refused:
                        run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
                    self.assertIn(PRIOR_JOB, str(refused.exception))
                elif change == 'owner':
                    turns.run(store_steps.Declared('written', {}), lambda c:
                        store_layout.take_over_reservation(c['catalogue'], project, PRIOR_JOB,
                                                           store_layout._canonical_job(job_id), False))
                    with self.assertRaises(store_layout.ReservationChanged):
                        run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
                else:
                    original = store_layout.take_over_reservation
                    observed = []

                    def held(conn, *args):
                        observed.append(store_layout.holds_of(conn, job_id))
                        return original(conn, *args)

                    with mock.patch.object(store_layout, 'take_over_reservation', held):
                        run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
                    self.assertEqual(observed, [frozenset({
                        store_layout.project_scope(project), store_layout.root_scope(ROOT_ID),
                    })])
                    self.assertEqual(self._cutover_route(turns, project), 'active')
                self.assertFalse(self._cutover_holds(turns, job_id))
                if change:
                    self.assertFalse((legacy / '.engine.migrated-to-v3').exists())

    def test_cutover_native_cut_each_boundary(self):
        from relay_engine.tests.test_store_steps import native_cut

        cases = [('cutover-backup', 'catalogue'), ('cutover-reserve', 'catalogue'),
                 ('move', 'rename'), ('cutover-activate', 'catalogue'), ('cutover-release', 'catalogue')]
        for step, effect in (('open', 'mkdir'), ('fill', 'file-sync'), ('seal', 'rename'),
                             ('aside', 'rename'), ('place', 'rename'), ('lock', 'chmod')):
            cases.extend(('marker-' + step, point) for point in ('intent', effect, 'receipt'))
        cases.extend((step, point) for step, effect in (('dispose-tomb', 'rename'),
                     ('dispose-clear', 'unlink')) for point in ('intent', effect, 'receipt'))
        for step, point in cases:
            with self.subTest(step=step, point=point):
                migrate, root, turns, legacy, job_id = self._cutover_fixture('native-' + step + '-' + point)
                project = self.checkpoint(root, job_id)[1]['project_id']
                run = lambda: run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
                disposal = step.startswith('dispose-')
                if disposal:
                    # Keep daemon.json present for the unlink cut, but stop
                    # before its mode is finalized so fill is still partial.
                    native_cut(run, 'marker-fill', 'before-fchmod', attempt=1)
                native_cut(run, step, point, dispose_slot='build' if disposal else None)
                if step.startswith('marker-') or disposal:
                    with mock.patch.object(migrate, '_fingerprint',
                                           side_effect=lambda *a, **k: self.fail(
                                               'fingerprinted after marker work began')), mock.patch.object(
                            store_steps, 'capture_preimage', side_effect=lambda *a, **k: self.fail(
                                'recaptured after marker work began')):
                        run()
                else:
                    run()
                self.assertEqual(self.checkpoint(root, job_id)[0], 'cutover')
                routes = turns.run(store_steps.Declared('read', {}), lambda c: c['catalogue'].execute(
                    'SELECT project_id,name,state,held_by_job FROM project_routes ORDER BY project_id').fetchall())
                self.assertEqual(routes, [(project, 'fixture', 'active', job_id)])
                self.assertFalse(self._cutover_holds(turns, job_id))
                self.assertEqual((legacy / '.engine/daemon.json').read_bytes(), store_steps.MARKER_DAEMON_JSON)
                with closing(store_steps.open_journal(self.job_path(root, job_id))) as journal:
                    self.assertEqual(journal.pending(), [])

    def test_decide_refused_after_cutover_intent(self):
        from relay_engine.tests.test_store_steps import native_cut

        for step in ('cutover-backup', 'move', None):
            with self.subTest(step=step):
                migrate, root, turns, legacy, job_id = self._cutover_fixture(f'native-decide-{step}')
                if step is None:
                    self.assertFalse(migrate.decide(root, turns, job_id, {'fixture': 'finished'}).unresolved())
                    continue
                phase, data = self.checkpoint(root, job_id)
                run = lambda: run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
                native_cut(run, step, 'intent')
                job = self.job_path(root, job_id)
                def snapshot():
                    database = job / 'job.sqlite3'
                    uri = database.as_uri() + '?mode=ro'
                    with closing(sqlite3.connect(uri, uri=True)) as conn:
                        rows = tuple(conn.execute(sql).fetchall() for sql in (
                            'SELECT * FROM checkpoints ORDER BY id',
                            'SELECT * FROM intents ORDER BY id',
                            'SELECT * FROM receipts ORDER BY intent_id',
                        ))
                    # SQLite WAL read marks are transient bookkeeping.
                    files = {name: value for name, value in source_snapshot(job).items()
                             if name != 'job.sqlite3-shm'}
                    return (files, rows, source_snapshot(legacy), self._cutover_holds(turns, job_id),
                            self._cutover_route(turns, data['project_id']))
                before = snapshot()
                expected = getattr(migrate, 'CutoverStarted', ())
                with self.assertRaises(expected or ValueError) as caught:
                    migrate.decide(root, turns, job_id, {'fixture': 'finished'})
                self.assertEqual(type(caught.exception).__name__, 'CutoverStarted')
                self.assertEqual(snapshot(), before)
                run()
                self.assertEqual(self._cutover_route(turns, data['project_id']), 'active')
                self.assertEqual(self.checkpoint(root, job_id)[1]['prepared'], data['prepared'])

    def test_cutover_name_taken_beside_schema_only_creation(self):
        from relay_engine import store_backup

        for timing in ('early', 'late', 'unrelated'):
            with self.subTest(timing=timing):
                migrate, root, turns, legacy, job_id = self._cutover_fixture('schema-only-' + timing)
                name = 'fixture' if timing != 'unrelated' else 'other'
                original = store_backup.backup
                project = self.checkpoint(root, job_id)[1]['project_id']
                job = self.job_path(root, job_id)
                before = source_snapshot(job), source_snapshot(legacy)

                competing = store_layout.ledger_path(root, PROJECT)

                def competing_snapshot():
                    route = turns.run(store_steps.Declared('read', {}), lambda c: store_layout._row(
                        c['catalogue'], 'SELECT project_id,name,state,held_by_job FROM project_routes '
                        'WHERE project_id=?', (PROJECT,)))
                    return route, source_snapshot(competing.parent)

                before_reservation = None

                def reserve():
                    nonlocal before_reservation
                    turns.run(store_steps.Declared('written', {}), lambda c:
                              store_layout.reserve_project(c['catalogue'], PROJECT, name, NOW_MS))
                    with closing(store_layout.open_ledger(root, PROJECT, create=True)):
                        pass
                    before_reservation = competing_snapshot()

                def interpose(*args, **kwargs):
                    reserve()
                    return original(*args, **kwargs)

                if timing != 'late':
                    reserve()
                caught = None
                with mock.patch.object(store_backup, 'backup', interpose if timing == 'late' else original):
                    try:
                        run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
                    except (store_layout.NameTaken, store_backup.BackupRefused) as exc:
                        caught = exc
                self.assertIs(type(caught), store_backup.BackupRefused if timing == 'unrelated'
                              else store_layout.NameTaken)
                if timing == 'unrelated':
                    self.assertEqual(caught.reason, 'creation-pending')
                else:
                    self.assertEqual((caught.name, caught.holder_project_id), (name, PROJECT))
                self.assertIsNotNone(before_reservation)
                self.assertEqual(competing_snapshot(), before_reservation)
                self.assertEqual(self._cutover_route(turns, PROJECT), 'creating')
                self.assertEqual(self._cutover_route(turns, project), 'not-found')
                self.assertEqual((source_snapshot(job), source_snapshot(legacy)), before)
                self.assertFalse((root / 'backups').exists())
                self.assertFalse(self._cutover_holds(turns, job_id))
                with closing(store_steps.open_journal(job)) as journal:
                    self.assertEqual(journal.pending(), [])

    def test_superseded_reserve_intent_resumes_to_refusal(self):
        import json
        from relay_engine import store_backup
        from relay_engine.tests.test_store_steps import native_cut

        for cut in (None, 'intent', 'catalogue', 'receipt'):
            with self.subTest(refusal_cut=cut):
                migrate, root, turns, legacy, job_id = self._cutover_fixture(f'refuse-cut-{cut}')
                job = self.job_path(root, job_id)
                _, data = self.checkpoint(root, job_id)
                run = lambda: run_cutover(migrate, root, turns, job_id, NOW_MS + 1)
                native_cut(run, 'cutover-reserve', 'intent')
                turns.run(store_steps.Declared('written', {}), lambda c:
                          store_layout.reserve_project(c['catalogue'], PROJECT, 'fixture', NOW_MS))
                if cut is not None:
                    native_cut(run, 'cutover-refuse', cut)
                for _ in range(2):
                    with self.assertRaises(store_layout.NameTaken) as caught:
                        run()
                    self.assertEqual((caught.exception.name, caught.exception.holder_project_id),
                                     ('fixture', PROJECT))
                self.assertFalse(self._cutover_holds(turns, job_id))
                self.assertEqual(self._cutover_route(turns, PROJECT), 'creating')
                self.assertEqual(self._cutover_route(turns, data['project_id']), 'not-found')
                self.assertFalse(store_layout.ledger_path(root, data['project_id']).exists())
                self.assertTrue((job / 'staging/ledger.sqlite3').exists())
                self.assertFalse((legacy / '.engine.migrated-to-v3').exists())
                with closing(store_steps.open_journal(job)) as journal:
                    reserve, refuse = [tuple(row) for row in journal._conn.execute(
                        "SELECT i.id,r.observed FROM intents i LEFT JOIN receipts r ON r.intent_id=i.id "
                        "WHERE i.step IN ('cutover-reserve','cutover-refuse') ORDER BY i.id")]
                    self.assertEqual(json.loads(reserve[1]) if reserve[1] else None,
                                     {'refused': refuse[0]})
                    self.assertEqual(journal.pending(), [])
                self.assertEqual(store_backup.backup(turns, root, 'daily', NOW_MS + 2).reason, 'daily')

    def _cancel_call(self, fixture, *, queue_step=None):
        migrate, root, turns, _, job = fixture
        return migrate.cancel(
            root, turns, job, queue_step=queue_step or self._undo_queue,
            blocked_error=self._QueueBlocked, now_ms=NOW_MS + 3,
        )

    def _cancel_lanes(self, fixture):
        _, root, _, _, job = fixture
        data = self.checkpoint(root, job)[1]
        project = store_layout.ledger_path(root, data['project_id'])
        folder = self.job_path(root, job)
        return project, folder / 'staging' / 'ledger.sqlite3', folder / 'cancelled'

    def _cancel_cut_at(self, fixture, step, method, operation=None, *, occurrence=1,
                       after=False):
        migrate, root, runner, _, job = fixture
        original = getattr(store_steps.Journal, method)
        observed = 0

        def interrupt(journal, step_or_id, *args):
            nonlocal observed
            label = step_or_id if method == 'intent' else store_layout._row(
                journal._conn, 'SELECT step FROM intents WHERE id=?', (step_or_id,),
            )[0]
            if label == step:
                observed += 1
                if observed == occurrence:
                    if after:
                        original(journal, step_or_id, *args)
                    raise InterruptedCopy(step)
            return original(journal, step_or_id, *args)

        with mock.patch.object(store_steps.Journal, method, interrupt):
            with self.assertRaisesRegex(InterruptedCopy, step):
                if operation is None:
                    run_cutover(migrate, root, runner, job, NOW_MS + 1)
                else:
                    operation()
        self.assertEqual(observed, occurrence)

    def _cancel_cutover(self, label, step='move', method='intent', *, after=False):
        fixture = self._cutover_fixture(label)
        self._cancel_cut_at(fixture, step, method, after=after)
        if step == 'move':
            self._cancel_lanes(fixture)[0].parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        return fixture

    def _cancel_select(self, fixture):
        migrate, root, turns, _, job = fixture
        _, _, parked = self._cancel_lanes(fixture)
        before = source_snapshot(parked.parent)
        chosen = migrate.migration_next_command(root, turns, job)
        self.assertEqual(source_snapshot(parked.parent), before)
        return chosen

    def _cancel_finished(self, fixture, *, absent_route=False, clear_sources=True):
        _, root, turns, _, job = fixture
        phase, data = self.checkpoint(root, job)
        self.assertEqual(phase, 'cancel')
        self.assertFalse(self._cutover_holds(turns, job))
        if absent_route:
            self.assertIsNone(self._undo_route_state(turns, data['project_id']))
        else:
            self.assertEqual(self._undo_route_state(turns, data['project_id']), ('creating', job))
        if clear_sources:
            for lane in self._cancel_lanes(fixture)[:2]:
                for suffix in ('', '-wal', '-shm', '-journal'):
                    self.assertFalse(os.path.lexists(str(lane) + suffix))

    def _cancel_refused(self, fixture, reason, *, queue_step=None):
        migrate, root, turns, legacy, job = fixture
        before = self._migration_journal_rows(root, job)
        files = source_snapshot(root / 'projects'), self._undo_files(legacy)
        held = self._cutover_holds(turns, job)
        with self.assertRaises(migrate.CancelRefused) as got:
            self._cancel_call(fixture, queue_step=queue_step)
        self.assertEqual(got.exception.reason, reason)
        self.assertEqual(self._migration_journal_rows(root, job), before)
        self.assertEqual((source_snapshot(root / 'projects'), self._undo_files(legacy)), files)
        self.assertEqual(self._cutover_holds(turns, job), held)

    def test_cancel_with_no_hold(self):
        f = self._cancel_cutover('cancel-no-hold', 'cutover-backup', after=True)
        _, root, turns, legacy, job = f
        self.assertFalse(self._cutover_holds(turns, job))
        journal = self._migration_journal_rows(root, job)
        snapshots = self._undo_files(legacy), source_snapshot(root / 'projects')
        staging = source_snapshot(self._cancel_lanes(f)[1].parent)
        self.assertEqual(self._cancel_select(f), 'cancel')
        with mock.patch.object(store_layout, 'take_holds', wraps=store_layout.take_holds) as take, \
                mock.patch.object(store_layout, 'release_holds', wraps=store_layout.release_holds) as release:
            self._cancel_call(f)
        take.assert_not_called()
        release.assert_not_called()
        self.assertEqual(journal[1:], self._migration_journal_rows(root, job)[1:])
        self.assertEqual((self._undo_files(legacy), source_snapshot(root / 'projects')), snapshots)
        self.assertEqual(source_snapshot(self._cancel_lanes(f)[1].parent), staging)
        self._cancel_finished(f, absent_route=True, clear_sources=False)

    def test_cancel_before_backup_releases_holds(self):
        f = self._cancel_cutover('cancel-backup-hold', 'cutover-backup', 'receipt')
        _, root, turns, legacy, job = f
        self.assertTrue(self._cutover_holds(turns, job))
        before = self._undo_files(legacy), self._cancel_other_projects(root, turns, job)
        self._cancel_call(f)
        self._cancel_finished(f, absent_route=True)
        self.assertEqual((self._undo_files(legacy),
                          self._cancel_other_projects(root, turns, job)), before)
        self.assertEqual(len(list((root / 'backups').glob('*-before-move'))), 1)

    def test_cancel_after_move_sets_ledger_aside(self):
        f = self._cancel_cutover('cancel-move-breach', after=True)
        ledger, _, parked = self._cancel_lanes(f)
        ledger.write_bytes(b'file that breached the forward move fence')
        with self.assertRaises(store_steps.FenceBreach):
            run_cutover(f[0], f[1], f[2], f[4], NOW_MS + 1)
        self._cancel_call(f)
        self._cancel_finished(f)
        self.assertEqual((parked / 'project' / ledger.name).read_bytes(),
                         b'file that breached the forward move fence')

    def test_cancel_restores_marked_roots(self):
        from relay_engine.tests.test_store_steps import native_cut

        fixture = self._cutover_fixture('cancel-two-of-three-roots', third=True)
        _migrate, root, _turns, _legacy, job = fixture
        roots = [Path(item['path']) for item in self.checkpoint(root, job)[1]['roots']]
        preimages = [self._undo_files(path) for path in roots]
        self._cancel_cut_at(fixture, 'marker-lock', 'receipt', occurrence=2, after=True)
        self.assertEqual(len(roots), 3)
        for key, path in enumerate(roots):
            self.assertEqual((path / '.engine.migrated-to-v3').is_dir(), key < 2)
        self._cancel_call(fixture)
        self.assertEqual([self._undo_files(path) for path in roots], preimages)
        self._cancel_finished(fixture)

        for step, boundary in (
            ('marker-aside', 'intent'), ('marker-aside', 'receipt'),
            ('marker-place', 'intent'), ('marker-place', 'rename'),
            ('marker-place', 'receipt'), ('marker-lock', 'intent'),
            ('marker-lock', 'receipt'), ('marker-seal', 'receipt'),
        ):
            with self.subTest(step=step, boundary=boundary):
                f = self._cutover_fixture(f'cancel-{step}-{boundary}', paired=True)
                migrate, root, turns, _, job = f
                paths = [Path(item['path']) for item in self.checkpoint(root, job)[1]['roots']]
                before = [self._undo_files(path) for path in paths]
                native_cut(lambda: run_cutover(migrate, root, turns, job, NOW_MS + 1), step, boundary)
                cut_rows = self._migration_journal_rows(root, job)
                if (step, boundary) == ('marker-aside', 'receipt'):
                    self.assertFalse((paths[0] / '.engine').exists())
                if step == 'marker-place':
                    self.assertEqual((paths[0] / '.engine').exists(), boundary != 'intent')
                control = step == 'marker-seal'
                if control:
                    before[0] = self._undo_files(paths[0])
                    self.assertTrue(list(paths[0].glob('.marker-stage-*')))
                self.assertEqual(self._cancel_select(f), 'cancel')
                real_release = store_layout.release_holds
                releases = []
                def release(conn, target_job):
                    self.assertEqual(target_job, job)
                    self.assertEqual([self._undo_files(path) for path in paths], before)
                    self.assertTrue(store_layout.holds_of(conn, job))
                    releases.append(target_job)
                    return real_release(conn, target_job)
                with mock.patch.object(store_layout, 'release_holds', release):
                    self._cancel_call(f)
                self._cancel_finished(f)
                self.assertEqual(releases, [job])
                self.assertEqual([self._undo_files(path) for path in paths], before)
                journal = self._migration_journal_rows(root, job)
                names = [row[1] for row in journal[1][len(cut_rows[1]):]]
                measured = [name for name in names if name.startswith(('marker-', 'inverse-'))]
                forward = ['marker-aside', 'marker-place', 'marker-lock']
                inverse = ['inverse-unlock', 'inverse-unplace', 'inverse-restore']
                if control:
                    expected = []
                else:
                    offset = forward.index(step) + 1
                    expected = forward[offset:] + inverse
                    self.assertEqual(sum(row[1] == 'marker-lock' for row in journal[1]), 1)
                self.assertEqual(measured, expected)

    def test_cancel_after_activation_fences(self):
        f = self._cancel_cutover('cancel-activated', 'cutover-activate', 'receipt')
        _, root, turns, _, job = f
        project = self.checkpoint(root, job)[1]['project_id']
        self.assertEqual(self._undo_route_state(turns, project), ('active', job))
        calls = []
        def queue(conn, pid, jid, **kwargs):
            self.assertTrue(conn.in_transaction)
            calls.append((pid, jid))
        self._cancel_call(f, queue_step=queue)
        self._cancel_finished(f)
        self.assertEqual(calls, [(project, job)])
        self.assertIn(project, turns.fenced_projects)

    def test_cancel_refusals(self):
        f = self._cutover_fixture('cancel-not-started')
        lock = f[1] / 'jobs.lock'
        self.assertFalse(lock.exists())
        self._cancel_refused(f, 'not-started')
        self.assertFalse(lock.exists())
        with self.assertRaises(f[0].CancelRefused) as missing:
            self._cancel_call((*f[:4], PRIOR_JOB))
        self.assertEqual(missing.exception.reason, 'no-job')
        real_lock = store_backup.jobs_lock
        with real_lock(f[1]), mock.patch.object(
                store_backup, 'jobs_lock', lambda root: real_lock(root, wait_s=0)):
            with self.assertRaises(store_backup.JobsBusy):
                self._cancel_call(f)
        migrate, root, turns, _, job = f
        run_cutover(migrate, root, turns, job, NOW_MS + 1)
        self._cancel_refused(f, 'finished-cutover')
        drift = self._cancel_cutover('cancel-drift', 'cutover-activate')
        (drift[3] / '.engine.migrated-to-v3' / 'ledger.db').write_bytes(b'changed legacy bytes')
        self._cancel_refused(drift, 'root-drift')
        with self.assertRaises(drift[0].CancelRefused) as changed:
            self._cancel_call(drift)
        self.assertIn('ledger.db', changed.exception.details['detail'])
        self.assertIn('changed', changed.exception.details['detail'])
        held = self._cancel_cutover('cancel-another-holder', 'cutover-backup', after=True)
        _, root, turns, _, job = held
        scope = store_layout.project_scope(self.checkpoint(root, job)[1]['project_id'])
        turns.run(store_steps.Declared('written', {}), lambda c:
                  store_layout.take_holds(c['catalogue'], PRIOR_JOB, 'undo', (scope,), NOW_MS))
        self._cancel_refused(held, 'other-hold')

    def test_cancel_already_undone(self):
        f = self._undo_fixture('cancel-already-undone')[:5]
        self._undo_call(f[0], f[1], f[2], f[4])
        self.assertEqual(self.checkpoint(f[1], f[4])[0], 'undo')
        self._cancel_refused(f, 'already-undone')

    def test_cancel_uncommitted_reserve_with_no_hold_is_state_a(self):
        f = self._cancel_cutover('cancel-reserve-not-committed', 'cutover-reserve', after=True)
        _, root, turns, legacy, job = f
        project = self.checkpoint(root, job)[1]['project_id']
        self.assertIsNone(self._undo_route_state(turns, project))
        turns.run(store_steps.Declared('written', {}),
                  lambda conns: store_layout.release_holds(conns['catalogue'], job))
        before = self._undo_files(legacy), source_snapshot(self._cancel_lanes(f)[1].parent)
        self.assertEqual(self._cancel_select(f), 'cancel')
        self._cancel_call(f)
        self._cancel_finished(f, absent_route=True, clear_sources=False)
        self.assertEqual((self._undo_files(legacy),
                          source_snapshot(self._cancel_lanes(f)[1].parent)), before)

    def test_cancel_refused_reservation_is_state_a(self):
        f = self._cancel_cutover('cancel-refused-reservation', 'cutover-reserve', after=True)
        migrate, root, turns, legacy, job = f
        _, data = self.checkpoint(root, job)
        turns.run(store_steps.Declared('written', {}), lambda c:
                  store_layout.reserve_project(c['catalogue'], PROJECT, 'fixture', NOW_MS))
        with self.assertRaises(store_layout.NameTaken):
            run_cutover(migrate, root, turns, job, NOW_MS + 1)
        self.assertFalse(self._cutover_holds(turns, job))
        ledger, staging, parked = self._cancel_lanes(f)
        before = source_snapshot(staging.parent), self._undo_files(legacy)
        rows = self._migration_journal_rows(root, job)
        self.assertEqual(self._cancel_select(f), 'cancel')
        self._cancel_call(f)
        self._cancel_finished(f, absent_route=True, clear_sources=False)
        after = self._migration_journal_rows(root, job)
        self.assertEqual(after[0][:-1], rows[0])
        self.assertEqual(after[1:], rows[1:])
        self.assertEqual((source_snapshot(staging.parent), self._undo_files(legacy)), before)
        self.assertFalse(ledger.exists())
        self.assertFalse(parked.exists())
        self.assertEqual(self._cutover_route(turns, PROJECT), 'creating')
        self.assertEqual(self._cutover_route(turns, data['project_id']), 'not-found')

    def test_cancel_selector_checks_admission(self):
        for blocker in ('other-hold', 'unsafe-source', 'wrong-route', 'partial-hold'):
            with self.subTest(blocker=blocker):
                f = self._cancel_cutover('cancel-selector-' + blocker)
                migrate, root, turns, _, job = f
                _, data = self.checkpoint(root, job)
                scope = store_layout.project_scope(data['project_id'])
                if blocker == 'other-hold':
                    def interfere(conns):
                        cat = conns['catalogue']
                        cat.execute('DELETE FROM maintenance_holds WHERE scope=?', (scope,)).close()
                        store_layout.take_holds(cat, PRIOR_JOB, 'undo', (scope,), NOW_MS)
                    turns.run(store_steps.Declared('written', {}), interfere)
                elif blocker == 'unsafe-source':
                    ledger, staging, _ = self._cancel_lanes(f)
                    ledger.symlink_to(staging)
                elif blocker == 'wrong-route':
                    turns.run(store_steps.Declared('written', {}), lambda c: c['catalogue'].execute(
                        'UPDATE project_routes SET held_by_job=? WHERE project_id=?',
                        (PRIOR_JOB, data['project_id'])).close())
                else:
                    turns.run(store_steps.Declared('written', {}), lambda c: c['catalogue'].execute(
                        'DELETE FROM maintenance_holds WHERE scope=?', (scope,)).close())
                if blocker == 'partial-hold':
                    with self.assertRaises(migrate.HoldMissing):
                        self._cancel_call(f)
                else:
                    self._cancel_refused(f, 'unsafe-state' if blocker == 'wrong-route' else blocker)
                self.assertEqual(self._cancel_select(f), 'restore')
                backup, = (root / 'backups').glob('*-before-move')
                with self.assertRaises(store_backup.RestoreRefused) as stopped:
                    store_backup.restore(root, backup, PRIOR_JOB, serving_stopped=True,
                                         confirm=False, now_ms=NOW_MS + 4)
                self.assertEqual(stopped.exception.reason, 'job-open')

    def test_cancel_sets_aside_opaque_file(self):
        f = self._cancel_cutover('cancel-opaque')
        ledger, _, parked = self._cancel_lanes(f)
        payload = b'opaque and not a database'
        ledger.write_bytes(payload)
        original = sqlite3.connect
        def track(path, *args, **kwargs):
            self.assertNotIn(str(ledger), unquote(str(path)))
            return original(path, *args, **kwargs)
        with mock.patch.object(sqlite3, 'connect', track):
            self._cancel_call(f)
        self._cancel_finished(f)
        self.assertEqual((parked / 'project' / ledger.name).read_bytes(), payload)
        _, root, _, _, job = f
        self.assertIn(hashlib.sha256(payload).hexdigest(), str(self._migration_journal_rows(root, job)[1]))

    def test_cancel_keeps_wal_with_its_database(self):
        f = self._cancel_cutover('cancel-wal')
        _, staging, parked = self._cancel_lanes(f)
        # Keep a committed WAL transaction open so a mistaken prepare/checkpoint
        # cannot pass by observing an already checkpointed database.
        with closing(sqlite3.connect(staging, isolation_level=None)) as live:
            live.execute('PRAGMA journal_mode=WAL').close()
            live.execute('PRAGMA wal_autocheckpoint=0').close()
            live.execute('CREATE TABLE cancel_probe(value TEXT)').close()
            live.execute("INSERT INTO cancel_probe VALUES ('in the WAL')").close()
            paths = [Path(str(staging) + suffix) for suffix in ('', '-wal', '-shm')]
            expected = [path.read_bytes() for path in paths]
            self.assertGreater(len(expected[1]), 32)
            self._cancel_call(f)
            target = parked / 'staging' / staging.name
            self.assertEqual([Path(str(target) + suffix).read_bytes()
                              for suffix in ('', '-wal', '-shm')], expected)
            with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)) as moved:
                self.assertEqual(store_layout._row(moved, 'SELECT value FROM cancel_probe'), ('in the WAL',))
        self._cancel_finished(f)

    def test_cancel_refuses_unsafe_source(self):
        for kind in ('link', 'directory'):
            with self.subTest(kind=kind):
                f = self._cancel_cutover('cancel-unsafe-' + kind)
                ledger, staging, _ = self._cancel_lanes(f)
                if kind == 'link':
                    ledger.symlink_to(staging)
                else:
                    ledger.mkdir()
                self._cancel_refused(f, 'unsafe-source')

    def test_cancel_set_aside_crash(self):
        for corrupted in (False, True):
            with self.subTest(corrupted=corrupted):
                f = self._cancel_cutover(f'cancel-split-set-{corrupted}')
                ledger, _, parked = self._cancel_lanes(f)
                ledger.write_bytes(b'evidence main')
                wal = Path(str(ledger) + '-wal')
                wal.write_bytes(b'evidence side')
                target = parked / 'project' / ledger.name
                real = f[0]._cancel_rename
                def interrupt(*args, **kwargs):
                    real(*args, **kwargs)
                    if target.exists() and wal.exists():
                        raise InterruptedCopy('after first member')
                with mock.patch.object(f[0], '_cancel_rename', interrupt):
                    with self.assertRaisesRegex(InterruptedCopy, 'after first member'):
                        self._cancel_call(f)
                if corrupted:
                    target.write_bytes(b'operator changed it')
                    with self.assertRaises(store_steps.StepStateUnknown):
                        self._cancel_call(f)
                    self.assertEqual(target.read_bytes(), b'operator changed it')
                    self.assertEqual(wal.read_bytes(), b'evidence side')
                else:
                    self._cancel_call(f)
                    self._cancel_finished(f)
                    self.assertEqual(target.read_bytes(), b'evidence main')
                    self.assertEqual(Path(str(target) + '-wal').read_bytes(), b'evidence side')

    def test_cancel_release_receipt_crash(self):
        f = self._cancel_cutover('cancel-release-receipt')
        _, _, turns, _, job = f
        self._cancel_cut_at(f, 'cancel-release', 'receipt', lambda: self._cancel_call(f))
        self.assertFalse(self._cutover_holds(turns, job))
        self.assertEqual(self._cancel_select(f), 'cancel')
        self._cancel_call(f)
        self._cancel_finished(f)

    def test_cancelled_job_taken_over(self):
        f = self._cancel_cutover('cancel-takeover')
        migrate, root, turns, legacy, job = f
        self._cancel_cut_at(f, 'cancel-release', 'receipt', lambda: self._cancel_call(f))
        manifest = migrate.MigrationManifest('takeover', 'fixture', (legacy,))
        with self.assertRaisesRegex(ValueError, 'in progress'):
            migrate.start(root, turns, manifest, NOW_MS + 10)
        self._cancel_call(f)
        ledger, _, _ = self._cancel_lanes(f)
        wall = Path(str(ledger) + '-wal')
        wall.write_bytes(b'later side file blocks takeover')
        with self.assertRaises(store_layout.ReservationChanged):
            migrate.start(root, turns, manifest, NOW_MS + 10)
        wall.unlink()
        restarted, second = self._undo_recutover(migrate, root, legacy)
        project = self.checkpoint(root, job)[1]['project_id']
        self.assertEqual(self._undo_route_state(restarted, project), ('active', second))

    def _cancel_interrupted_undo(self, label, boundary, *, method='receipt', after=False):
        undo = self._undo_fixture(label)
        f = undo[:5]
        migrate, root, turns, _, job = f
        self._cancel_cut_at(f, boundary, method,
                            lambda: self._undo_call(migrate, root, turns, job), after=after)
        return f

    def test_stopped_undo_then_cancel(self):
        f = self._cancel_interrupted_undo('cancel-undo-breach', 'move', method='intent', after=True)
        migrate, root, turns, _, job = f
        ledger, _, parked = self._cancel_lanes(f)
        ledger.write_bytes(b'changed undo move source')
        with self.assertRaises(store_steps.FenceBreach):
            self._undo_call(migrate, root, turns, job)
        self.assertEqual(self._cancel_select(f), 'cancel')
        self._cancel_call(f)
        self._cancel_finished(f)
        self.assertEqual((parked / 'project' / ledger.name).read_bytes(), b'changed undo move source')

    def test_next_step_command_accepted(self):
        for method, step in (('receipt', 'cutover-backup'), ('intent', 'move'),
                             ('intent', 'marker-aside'), ('intent', 'marker-place'),
                             ('receipt', 'marker-place'), ('intent', 'marker-lock'),
                             ('receipt', 'marker-lock'), ('receipt', 'cutover-activate')):
            with self.subTest(step=step, method=method):
                f = self._cancel_cutover(f'cancel-selected-{method}-{step}', step, method)
                self.assertEqual(self._cancel_select(f), 'cancel')
                self._cancel_call(f)
                self._cancel_finished(f, absent_route=step == 'cutover-backup')
        f = self._cancel_cutover('cancel-select-continue', 'cutover-release', 'receipt')
        self.assertEqual(self._cancel_select(f), 'continue')
        run_cutover(f[0], f[1], f[2], f[4], NOW_MS + 2)
        self.assertEqual(self.checkpoint(f[1], f[4])[0], 'cutover')

        with self.subTest(step='before-backup-or-resume'):
            self._assert_next_step_before_backup_and_cancel_replay()
        with self.subTest(step='unclassifiable'):
            self._assert_next_step_unclassifiable_does_not_name_cancel()

    def _assert_next_step_before_backup_and_cancel_replay(self):
        f = self._cutover_fixture('continue-selected-before-backup')
        migrate, root, turns, _, job = f
        self.assertEqual(migrate.migration_next_command(root, turns, job, action='continue'),
                         'continue')
        run_cutover(migrate, root, turns, job, NOW_MS + 1)
        self.assertEqual(self.checkpoint(root, job)[0], 'cutover')

        f = self._cancel_interrupted_undo('cancel-selected-state-c', 'undo-route',
                                          method='intent', after=True)
        migrate, root, turns, _, job = f
        self.assertEqual(migrate.migration_next_command(root, turns, job, action='undo'), 'cancel')
        self._cancel_call(f)
        self._cancel_finished(f)

        f = self._cancel_cutover('cancel-selected-replay')
        migrate, root, turns, _, job = f
        self._cancel_cut_at(f, 'cancel-route', 'receipt', lambda: self._cancel_call(f), after=True)
        self.assertEqual(migrate.migration_next_command(root, turns, job, action='cancel'), 'cancel')
        self._cancel_call(f)
        self._cancel_finished(f)

    def _assert_next_step_unclassifiable_does_not_name_cancel(self):
        f = self._cancel_cutover('cancel-unclassifiable')
        migrate, root, turns, _, job = f
        turns.run(store_steps.Declared('written', {}),
                  lambda conns: store_layout.release_holds(conns['catalogue'], job))
        self._cancel_refused(f, 'unsafe-state')
        self.assertEqual(migrate.migration_next_command(root, turns, job, action='cancel'), 'restore')
        backup, = (root / 'backups').glob('*-before-move')
        report = store_backup.restore(root, backup, PRIOR_JOB, serving_stopped=True,
                                      confirm=False, now_ms=NOW_MS + 4)
        self.assertEqual(report.mode, 'readable')

    def test_cancel_rejects_new_wal_after_route_receipt(self):
        self._check_cancel_late_wal('cancel-route', 'receipt')

    def test_cancel_rejects_new_wal_after_route_intent(self):
        self._check_cancel_late_wal('cancel-route', 'intent')

    def test_cancel_rejects_new_wal_after_lane_intent(self):
        self._check_cancel_late_wal('cancel-set-aside', 'intent')

    def _check_cancel_late_wal(self, step, boundary):
        f = self._cancel_cutover(f'cancel-inventory-{step}-{boundary}')
        migrate, root, turns, _, job = f
        ledger, _, parked = self._cancel_lanes(f)
        ledger.write_bytes(b'original project evidence')
        self._cancel_cut_at(f, step, boundary, lambda: self._cancel_call(f), after=True)
        wal = Path(str(ledger) + '-wal')
        wal.write_bytes(b'new evidence after the route receipt')
        journal = self._migration_journal_rows(root, job)
        holds = self._cutover_holds(turns, job)
        with self.assertRaises(store_steps.StepStateUnknown) as got:
            self._cancel_call(f)
        self.assertNotIn('-wal', got.exception.before['source'])
        self.assertIn('-wal', got.exception.observed['source'])
        self.assertEqual(self._migration_journal_rows(root, job), journal)
        self.assertEqual(self._cutover_holds(turns, job), holds)
        self.assertEqual(ledger.read_bytes(), b'original project evidence')
        self.assertEqual(wal.read_bytes(), b'new evidence after the route receipt')
        self.assertFalse((parked / 'project' / ledger.name).exists())

    def test_cancel_orphaned_wal(self):
        f = self._cancel_cutover('cancel-orphan-wal')
        ledger, _, parked = self._cancel_lanes(f)
        for side in ('-wal', '-shm'):
            Path(str(ledger) + side).write_bytes(side.encode())
        self.assertFalse(ledger.exists())
        self._cancel_call(f)
        self._cancel_finished(f)
        for side in ('-wal', '-shm'):
            self.assertEqual((parked / 'project' / (ledger.name + side)).read_bytes(), side.encode())
        self._undo_recutover(f[0], f[1], f[3])

    def test_cancel_same_names_two_sources(self):
        f = self._cancel_cutover('cancel-same-name')
        ledger, staging, parked = self._cancel_lanes(f)
        self.assertEqual(ledger.name, staging.name)
        ledger.write_bytes(b'project evidence')
        staging.write_bytes(b'staging evidence')
        self._cancel_call(f)
        self._cancel_finished(f)
        self.assertEqual((parked / 'project' / ledger.name).read_bytes(), b'project evidence')
        self.assertEqual((parked / 'staging' / staging.name).read_bytes(), b'staging evidence')

    def test_cancel_after_uncommitted_undo_route(self):
        for blocker in ('none', 'first-v3-write', 'queue-blocked'):
            with self.subTest(blocker=blocker):
                f = self._cancel_interrupted_undo('cancel-undo-route-' + blocker, 'undo-route',
                                                  method='intent', after=True)
                _, root, turns, _, job = f
                project = self.checkpoint(root, job)[1]['project_id']
                self.assertEqual(self._undo_route_state(turns, project), ('active', job))
                self.assertFalse(self._cutover_holds(turns, job))
                calls = []
                def queue(cat, pid, key, **kwargs):
                    self.assertTrue(cat.in_transaction)
                    calls.append((pid, key))
                    if blocker == 'queue-blocked':
                        raise self._QueueBlocked(('pending-cross-project-permission',))
                if blocker == 'first-v3-write':
                    self._undo_native_relay(turns, project)
                if blocker != 'none':
                    self._cancel_refused(f, blocker, queue_step=queue)
                    self.assertEqual(self._undo_route_state(turns, project), ('active', job))
                else:
                    self._cancel_call(f, queue_step=queue)
                    self._cancel_finished(f)
                    self.assertIn(project, turns.fenced_projects)
                self.assertEqual(calls, [] if blocker == 'first-v3-write' else [(project, job)])

    def test_undo_past_release_points_to_undo(self):
        f = self._cancel_interrupted_undo('cancel-undo-released', 'undo-release')
        migrate, root, turns, _, job = f
        self.assertEqual(self._cancel_select(f), 'undo')
        self._cancel_refused(f, 'undo-release')
        self._undo_call(migrate, root, turns, job)
        self.assertEqual(self.checkpoint(root, job)[0], 'undo')

    def test_cutover_past_release_selects_continue(self):
        f = self._cancel_cutover('cancel-cutover-released', 'cutover-release', 'receipt')
        migrate, root, turns, _, job = f
        self.assertEqual(self._cancel_select(f), 'continue')
        self._cancel_refused(f, 'cutover-release')
        run_cutover(migrate, root, turns, job, NOW_MS + 2)
        self.assertEqual(self.checkpoint(root, job)[0], 'cutover')
        self._cancel_refused(f, 'finished-cutover')
        before = self._cancel_cutover('cancel-before-cutover-release', 'cutover-release')
        self.assertEqual(self._cancel_select(before), 'cancel')

    def test_cancel_in_progress_stays_d(self):
        f = self._cancel_cutover('cancel-was-held')
        self._cancel_cut_at(f, 'cancel-route', 'intent', lambda: self._cancel_call(f), after=True)
        self.assertEqual(self._cancel_select(f), 'cancel')
        self._cancel_call(f)
        self._cancel_finished(f)

    def test_cancel_resumes(self):
        f = self._cancel_cutover('cancel-move-done')
        ledger, _, parked = self._cancel_lanes(f)
        ledger.write_bytes(b'move once')
        self._cancel_cut_at(f, 'cancel-set-aside', 'receipt', lambda: self._cancel_call(f),
                            occurrence=2, after=True)
        self.assertEqual((parked / 'project' / ledger.name).read_bytes(), b'move once')
        with mock.patch.object(f[0], '_cancel_rename', side_effect=AssertionError('repeated rename')):
            self._cancel_call(f)
        self._cancel_finished(f)

    def _cancel_other_projects(self, root, turns, job_id):
        migrating = self.checkpoint(root, job_id)[1]['project_id']
        def observe(conns):
            conn = conns['catalogue']
            return (
                store_backup._rows(conn, 'SELECT * FROM project_routes WHERE project_id<>?', (migrating,)),
                store_backup._rows(conn, 'SELECT * FROM queue_items WHERE project_id<>?', (migrating,)),
            )
        return turns.run(store_steps.Declared('read', {}), observe)

    def test_cancel_spares_other_projects(self):
        from relay_engine.api_principals import ServicePrincipal
        from relay_engine.operator_queue import records

        for case in ('a', 'b', 'c', 'd'):
            with self.subTest(case=case):
                label = 'cancel-spares-unrelated-' + case
                if case == 'a':
                    f = self._cancel_cutover(label, 'cutover-backup', after=True)
                elif case == 'b':
                    f = self._cancel_cutover(label, 'cutover-activate', 'receipt')
                elif case == 'c':
                    f = self._cancel_interrupted_undo(label, 'undo-route', method='intent', after=True)
                else:
                    f = self._cancel_cutover(label)
                    self._cancel_cut_at(f, 'cancel-route', 'receipt',
                                        lambda: self._cancel_call(f), after=True)
                _, root, turns, _, job = f
                with closing(store_layout.open_catalogue(root)) as cat, cat:
                    store_layout.reserve_project(cat, PROJECT, 'unrelated', NOW_MS)
                    store_layout.activate_project(cat, PROJECT)
                    go_ahead = records.raise_item(
                        cat, ServicePrincipal('authority_service'),
                        records.RaiseRequest('merge_go_ahead', None, PROJECT,
                                             {'sentence': 'Other project go-ahead.'},
                                             {'claim_id': 'other-proposal', 'repository_id': 'repo',
                                              'pr': 1, 'head': 'head', 'target_branch': 'main',
                                              'verification_state': 'pending', 'blocking_findings': [],
                                              'reviewer': 'assigned'},
                                             'other-go-ahead', 'other-operation'),
                        NOW_MS, enabled=frozenset({'pr1', 'pr2', 'pr3', 'pr3c', 'pr4', 'pr5', 'pr6'}),
                    )
                    self.assertIsInstance(go_ahead, records.RaiseResult)
                with closing(store_layout.open_ledger(root, PROJECT, create=True)) as other, other:
                    other.execute('INSERT INTO projects (id,name,created_at) VALUES (?,?,?)',
                                  (PROJECT, 'unrelated', NOW_MS)).close()
                ledger = store_layout.ledger_path(root, PROJECT)
                before = self._cancel_other_projects(root, turns, job), ledger.read_bytes()
                self.assertTrue(before[0][0])
                self.assertTrue(before[0][1])
                self._cancel_call(f, queue_step=records.undo_step)
                self._cancel_finished(f, absent_route=case == 'a', clear_sources=case != 'a')
                self.assertEqual((self._cancel_other_projects(root, turns, job), ledger.read_bytes()),
                                 before)
