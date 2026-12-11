"""Provisioning over the real writer and the local signed API."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
import json
import logging
import os
from pathlib import Path
import select
import shlex
import sqlite3
import stat
import subprocess
import sys
from threading import Barrier
import time
import unittest
from unittest.mock import patch

from relay_engine import api_client, api_platform, api_writer, store_layout, submit
from relay_engine.tests import test_api_relay_read as read_fixture
from relay_engine.tests.test_submit import draft


def bytecode_state(tools):
    """Each .pyc file under tools/, with its inode and modification time."""
    state = {}
    for path in tools.rglob('*.pyc'):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        state[path.relative_to(tools).as_posix()] = (info.st_ino, info.st_mtime_ns)
    return state


def bytecode_written(tools, before):
    """The .pyc files under tools/ that are new, or whose inode or modification time changed."""
    after = bytecode_state(tools)
    return sorted(name for name, row in after.items() if before.get(name) != row)


def bytecode_message(written):
    return (f'this run left {len(written)} new or rewritten .pyc file(s) under tools/: '
            + ', '.join(written)
            + '. Another module running at the same time in the same clone may have written them; '
              "the batch's closing .pyc check names each file and its time.")


TARGET = 'b30dece0-2fd8-4040-96c8-61649fad200c'
OTHER = 'c1b4db12-6a9e-419c-8002-7c3a918d2c41'
ALTERNATE = 'b7c4858f-a89e-4a2b-bfd9-3577a6acac8f'
ADDRESS = 'platform.reviewer@project'
SKILL = 'adt-pair:pair-implementer'
BOOT_LIVE_STARTUP_TIMEOUT_S = 30


class ProvisioningTests(unittest.TestCase):
    setUp = read_fixture.RelayReadTests.setUp
    start = read_fixture.RelayReadTests.start
    client = read_fixture.RelayReadTests.client
    open_signed = read_fixture.RelayReadTests.sign_in
    success = read_fixture.RelayReadTests.success
    refuse = read_fixture.RelayReadTests.refuse
    read = read_fixture.RelayReadTests.read
    submit = read_fixture.RelayReadTests.submit
    write = read_fixture.RelayReadTests.write
    observe = read_fixture.RelayReadTests.observe
    add_team = read_fixture.RelayReadTests.add_team
    def setup_issue(self, *, alternate=False, older=0):
        def seed(conn):
            self.add_team(conn, 'elsewhere')
            conn.execute("INSERT INTO seats(id,team_instance_id,role,state)"
                         " VALUES (?,'team','reviewer','vacant'),"
                         " (?,'elsewhere','implementer','vacant')", (TARGET, OTHER)).close()
            if alternate:
                # The shared sign-in fixture uses a short id for its occupied member.
                # Use a canonical id for the alternate seat's real provisioning paths.
                self.add_team(conn, 'members')
                conn.execute("UPDATE seats SET team_instance_id='members' WHERE id='implementer'").close()
                conn.execute("INSERT INTO seats(id,team_instance_id,role,state)"
                             " VALUES (?,'team','implementer','vacant')", (ALTERNATE,)).close()
        self.start(seed=seed)
        self.planner = self.open_signed('planner')
        older_ids = [self.submit(self.planner, draft(to='platform.reviewer',
            subject=f'Older relay {i}'), f'older-{i}')['relay_id'] for i in range(older)]
        self.boot = self.submit(self.planner, draft(to='platform.reviewer',
            subject='Boot', body='Read me by id\n'), 'boot')['relay_id']
        self.key_id = submit.new_uuid7(next(self.clock))
        self.request = {'seat_address': ADDRESS, 'skill': SKILL, 'boot_relay_id': self.boot,
                        'key_id': self.key_id}
        return older_ids

    def issue(self, client=None, **overrides):
        return (client or self.planner).call('seat.issue', self.request | overrides)

    def key_path(self):
        return store_layout.key_path(self.root, read_fixture.PROJECT, TARGET, self.key_id)

    def boot_path(self):
        return store_layout.boot_path(self.root, read_fixture.PROJECT, TARGET, self.key_id)

    def sign_in_issued(self, suffix='first'):
        key = api_client.read_key_file(str(self.key_path()))
        self.keys['issued'] = {'key_id': key.key_id, 'key_secret': key.key_secret}
        client = self.open_signed('issued', suffix=suffix)

        def active_session(conn):
            with closing(conn.execute('SELECT seat_id FROM seat_sessions'
                                      ' WHERE host=? AND host_session_id=? AND ended_at IS NULL',
                                      ('codex', f'test-issued-{suffix}'))) as rows:
                return rows.fetchall()

        self.assertEqual(self.observe(active_session), [(TARGET,)])
        return client

    def rows(self):
        def select(conn):
            with closing(conn.execute('SELECT seat_id,key_id,ended_at FROM seat_occupants'
                                      ' WHERE seat_id=?', (TARGET,))) as rows:
                return rows.fetchall()
        return self.observe(select)

    def test_operations_compile(self):
        row = api_platform.build_platform().registry.operations['seat.issue']
        self.assertEqual((row.principal, row.effect, row.retry, row.browser_get),
                         ('seat_session', 'seat_provision', 'read_repeat', 'none'))

    def test_platform_operations_dispatch(self):
        composition = api_platform.build_platform().composition
        self.assertEqual(composition.owners['seat.issue'], 'platform')

    def test_real_component_dispatch(self):
        self.setup_issue()
        self.assertEqual(self.success(self.issue())['seat_address'], ADDRESS)

    def test_issue_writes_route_files_occupant_row(self):
        self.setup_issue()
        stdout, stderr = StringIO(), StringIO()
        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record)

        logger = logging.getLogger()
        original_level = logger.level
        capture = Capture()
        logger.addHandler(capture)
        logger.setLevel(logging.DEBUG)
        try:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = self.success(self.issue())
        finally:
            logger.setLevel(original_level)
            logger.removeHandler(capture)
            capture.close()

        self.assertEqual(result, {'seat_address': ADDRESS,
                                 'key_path': str(self.key_path().resolve()),
                                 'boot_path': str(self.boot_path().resolve())})
        key = api_client.read_key_file(result['key_path'])
        self.assertEqual(self.key_path().read_text(), f'adt-seat-key-v1 {self.key_id} {key.key_secret}\n')
        self.assertEqual(stat.S_IMODE(self.key_path().stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.key_path().parent.stat().st_mode), 0o700)
        self.assertEqual(self.boot_path().read_text().splitlines(), [
            SKILL, ADDRESS, 'adt connect --key ' + shlex.quote(result['key_path']),
            'adt read ' + self.boot, 'This file grants no work authority.'])
        self.assertEqual(self.rows(), [(TARGET, self.key_id, None)])
        with closing(store_layout.open_catalogue_readonly(self.root)) as catalogue:
            self.assertEqual(store_layout.route_key(catalogue, self.key_id), read_fixture.PROJECT)
        def outbox(conn):
            with closing(conn.execute('SELECT * FROM lifecycle_outbox')) as rows:
                names = [column[0] for column in rows.description]
                return [dict(zip(names, row)) for row in rows]
        events = self.observe(outbox)
        issued = [row for row in events if row['seat_id'] == TARGET]
        self.assertEqual([row['subkind'] for row in issued], ['seat_registered'])

        def issuing_occupant(conn):
            with closing(conn.execute('SELECT occupant_id FROM seat_sessions'
                                      ' WHERE host_session_id=? AND ended_at IS NULL',
                                      ('test-planner-original',))) as rows:
                return rows.fetchone()[0]

        self.assertEqual((issued[0]['actor_kind'], issued[0]['actor_occupant_id']),
                         ('occupant', self.observe(issuing_occupant)))
        captured = {
            'answer and persisted events': json.dumps([result, events]),
            'boot file': self.boot_path().read_text(),
            'log records': '\n'.join(repr(vars(record)) for record in records),
            'service stdout': stdout.getvalue(),
            'service stderr': stderr.getvalue(),
        }
        for surface, content in captured.items():
            with self.subTest(surface=surface):
                self.assertFalse(key.key_secret in content, 'issued key secret escaped')

    def test_issued_key_signs_in(self):
        self.setup_issue()
        self.success(self.issue())
        self.sign_in_issued()

    def test_issue_refusals(self):
        self.setup_issue()
        member = self.open_signed('implementer')
        for client, addr, boot, code, cause in (
            (member, ADDRESS, self.boot, 'E_API_AUTH', 'not_top_seat'),
            (self.planner, 'platform.planner@project', self.boot, 'E_API_AUTH', 'not_top_seat'),
            (self.planner, 'elsewhere.implementer@project', self.boot, 'E_API_AUTH', 'not_top_seat'),
            (self.planner, 'platform.reviewer@other', self.boot, 'E_API_NOT_FOUND', 'seat_unknown'),
            (self.planner, ADDRESS, 'missing', 'E_API_CONFLICT', 'boot_relay_invalid'),
        ):
            with self.subTest(cause=cause, address=addr):
                self.refuse(self.issue(client, seat_address=addr, boot_relay_id=boot), code, cause)
                self.assertFalse(self.key_path().parent.exists())
        self.success(self.issue())
        fresh = submit.new_uuid7(next(self.clock))
        self.refuse(self.issue(key_id=fresh), 'E_API_CONFLICT', 'seat_occupied')
        self.assertEqual(self.rows(), [(TARGET, self.key_id, None)])
        self.write(lambda conn: conn.execute("UPDATE seats SET state='stood-down' WHERE id=?",
                                             (TARGET,)).close())
        self.refuse(self.issue(key_id=fresh), 'E_API_AUTH', 'seat_stood_down')
        self.assertFalse(any('.tmp-' in path.name for path in self.key_path().parent.iterdir()))

    def test_issue_interruptions(self):
        self.setup_issue()
        from relay_engine import api_provisioning_service as service
        writer = self.service.writer
        normal = writer.submit
        with patch.object(writer, 'submit', side_effect=api_writer.WriterUnavailable('fixture')):
            self.refuse(self.issue(), 'E_API_UNAVAILABLE', 'runtime_not_ready')
        self.assertFalse(self.key_path().exists())
        with closing(store_layout.open_catalogue_readonly(self.root)) as catalogue:
            self.assertEqual(store_layout.route_key(catalogue, self.key_id), read_fixture.PROJECT)
        with patch.object(service.lifecycle_outbox, 'append_seat_row', side_effect=ValueError('fixture')):
            self.refuse(self.issue(), 'E_API_INTERNAL', 'handler_fault')
        before = self.key_path().read_bytes(), self.boot_path().read_bytes()
        self.assertEqual(self.rows(), [])

        def without_answer(project, job):
            self.assertTrue(normal(project, job).commit)
            return api_writer.JobOutcome(False, None, indeterminate=True)

        with patch.object(writer, 'submit', side_effect=without_answer):
            self.refuse(self.issue(), 'E_API_INTERNAL', 'handler_fault')
        self.assertEqual(self.rows(), [(TARGET, self.key_id, None)])
        self.success(self.issue())
        self.assertEqual((self.key_path().read_bytes(), self.boot_path().read_bytes()), before)

    def test_issue_catalogue_identity_missing(self):
        self.setup_issue()
        path = store_layout.catalogue_path(self.root)
        with closing(sqlite3.connect(path)) as catalogue:
            with closing(catalogue.execute('SELECT * FROM catalogue_identity WHERE id=1')) as rows:
                identity = rows.fetchone()
            with catalogue:
                catalogue.execute('DELETE FROM catalogue_identity WHERE id=1').close()
            try:
                result = self.issue()
            finally:
                with catalogue:
                    catalogue.execute('INSERT INTO catalogue_identity VALUES (?, ?, ?, ?)',
                                      identity).close()

        self.refuse(result, 'E_API_UNAVAILABLE', 'runtime_not_ready')
        self.assertFalse(self.key_path().exists())
        self.assertFalse(self.boot_path().exists())
        self.assertEqual(self.rows(), [])

    def test_issue_ledger_missing_during_replacement(self):
        self.setup_issue()
        from relay_engine.api_provisioning_service import ProvisionJob
        writer = self.service.writer
        normal = writer.submit
        path = store_layout.ledger_path(self.root, read_fixture.PROJECT)
        saved = path.with_name('provisioning-saved-ledger')

        def submit_during_replacement(project, job):
            if not isinstance(job, ProvisionJob):
                return normal(project, job)
            # The writer's own declaration check sees the interrupted replacement.
            path.rename(saved)
            try:
                return normal(project, job)
            finally:
                saved.rename(path)

        with patch.object(writer, 'submit', side_effect=submit_during_replacement):
            self.refuse(self.issue(), 'E_API_UNAVAILABLE', 'runtime_not_ready')
        self.assertFalse(self.key_path().exists())
        self.assertFalse(self.boot_path().exists())
        self.assertEqual(self.rows(), [])

    def test_same_attempt_serialized(self):
        self.setup_issue()
        # Two API connections resume the same authenticated binding.
        key = api_client.SeatKey(**self.keys['planner'])
        resumed = self.client()
        binding = self.observe(lambda conn: conn.execute(
            'SELECT id FROM seat_sessions WHERE host_session_id=?', ('test-planner-original',)).fetchone()[0])
        self.success(resumed.call('session.resume', {'key_id': key.key_id,
            'key_secret': key.key_secret, 'session_id': binding}))
        barrier = Barrier(2)
        def issue(client):
            barrier.wait(5)
            return self.success(self.issue(client))
        with ThreadPoolExecutor(2) as pool:
            a, b = (pool.submit(issue, client) for client in (self.planner, resumed))
            self.assertEqual(a.result(10), b.result(10))
        self.assertEqual(self.rows(), [(TARGET, self.key_id, None)])

    def test_queued_issue_stale_binding(self):
        self.setup_issue()
        writer = self.service.writer
        normal = writer.submit
        key = api_client.SeatKey(**self.keys['planner'])
        current = self.planner
        for action in ('end', 'move'):
            with self.subTest(action=action):
                trigger = self.client()
                from relay_engine.api_provisioning_service import ProvisionJob
                def submit_after_change(project, job):
                    if isinstance(job, ProvisionJob):
                        if action == 'end':
                            session = self.observe(lambda conn: conn.execute(
                                'SELECT id FROM seat_sessions WHERE occupant_id=? AND ended_at IS NULL',
                                (job.binding.occupant_id,)).fetchone()[0])
                            self.success(trigger.call('session.resume', {'key_id': key.key_id,
                                'key_secret': key.key_secret, 'session_id': session}))
                            self.success(trigger.call('session.end', {'key_id': key.key_id,
                                'key_secret': key.key_secret, 'session_id': session,
                                'operation_key': 'end-queued'}))
                        else:
                            self.open_signed('planner', suffix='moved')
                    return normal(project, job)
                with patch.object(writer, 'submit', side_effect=submit_after_change):
                    self.refuse(self.issue(current), 'E_API_AUTH', 'session_not_current')
                self.assertFalse(self.key_path().parent.exists())
                self.assertEqual(self.rows(), [])
                if action == 'end':
                    current = self.open_signed('planner', suffix='after-end')

    def test_refused_attempt_files_survive(self):
        self.setup_issue()
        from relay_engine import api_keys, provisioning_files
        files = provisioning_files
        files.seat_folder(str(self.root), read_fixture.PROJECT, TARGET)
        secret = api_keys.new_key_secret()
        key_bytes = f'adt-seat-key-v1 {self.key_id} {secret}\n'.encode()
        files.publish_file(str(self.key_path()), key_bytes)
        files.publish_file(str(self.boot_path()),
                           files.boot_bytes(SKILL, ADDRESS, str(store_layout.key_path(
                               store_layout.resolve_root(self.root), read_fixture.PROJECT, TARGET, self.key_id)),
                                            self.boot))
        occupied = self.success(self.issue(key_id=submit.new_uuid7(next(self.clock))))
        self.refuse(self.issue(), 'E_API_CONFLICT', 'seat_occupied')
        self.assertEqual(self.key_path().read_bytes(), key_bytes)
        def vacate(conn):
            conn.execute('UPDATE seat_occupants SET ended_at=? WHERE key_id=?',
                         (next(self.clock), Path(occupied['key_path']).stem)).close()
            conn.execute("UPDATE seats SET state='vacant' WHERE id=?", (TARGET,)).close()
        self.write(vacate)
        self.success(self.issue())
        self.assertEqual(self.key_path().read_bytes(), key_bytes)
        self.sign_in_issued()

    def test_paused_run_after_commit_and_loss(self):
        self.setup_issue()
        writer = self.service.writer
        normal = writer.submit
        original = self.client()
        key = api_client.SeatKey(**self.keys['planner'])
        session = self.observe(lambda c: c.execute('SELECT id FROM seat_sessions'
            ' WHERE host_session_id=?', ('test-planner-original',)).fetchone()[0])
        self.success(original.call('session.resume', {'key_id': key.key_id,
            'key_secret': key.key_secret, 'session_id': session}))
        from relay_engine.api_provisioning_service import ProvisionJob
        class Once:
            first = True
            before = ()
            def __call__(inner, project, job):
                if isinstance(job, ProvisionJob) and inner.first:
                    inner.first = False
                    self.success(self.issue(original))
                    self.key_path().unlink()
                    inner.before = tuple(self.key_path().parent.iterdir())
                return normal(project, job)
        pause = Once()
        with patch.object(writer, 'submit', side_effect=pause):
            self.refuse(self.issue(), 'E_API_CONFLICT', 'key_material_lost')
        self.assertEqual(tuple(self.key_path().parent.iterdir()), pause.before)

    def test_issue_invalid_uncommitted_key_file_is_preserved(self):
        self.setup_issue()
        from relay_engine import provisioning_files
        provisioning_files.seat_folder(str(self.root), read_fixture.PROJECT, TARGET)
        path = self.key_path()
        external = self.base / 'outside.key'
        contents = f'adt-seat-key-v1 {self.key_id} {"a" * 43}\n'.encode('ascii')
        external.write_bytes(contents)
        external.chmod(0o600)
        path.symlink_to(external)
        self.refuse(self.issue(), 'E_API_CONFLICT', 'key_file_invalid')
        self.assertTrue(path.is_symlink())
        self.assertEqual(path.readlink(), external)
        self.assertEqual(external.read_bytes(), contents)

        path.unlink()
        path.write_bytes(b'foreign file')
        path.chmod(0o600)
        self.refuse(self.issue(), 'E_API_CONFLICT', 'key_file_invalid')
        self.assertEqual(path.read_bytes(), b'foreign file')
        self.assertFalse(self.boot_path().exists())
        self.assertEqual(self.rows(), [])

    def test_k_states_issue(self):
        self.setup_issue(alternate=True)
        result = self.success(self.issue())
        original_key = self.key_path().read_bytes()
        original_boot = self.boot_path().read_bytes()
        self.assertEqual(self.success(self.issue()), result)
        self.boot_path().unlink()
        self.assertEqual(self.success(self.issue()), result)
        self.assertEqual(self.boot_path().read_bytes(), original_boot)
        self.boot_path().write_bytes(b'different')
        self.refuse(self.issue(), 'E_API_CONFLICT', 'boot_file_mismatch')
        self.assertEqual(self.boot_path().read_bytes(), b'different')
        self.key_path().unlink()
        self.refuse(self.issue(), 'E_API_CONFLICT', 'key_material_lost')
        self.assertFalse(self.key_path().exists())
        self.key_path().write_bytes(original_key[:-44] + b'z' * 43 + b'\n')
        self.key_path().chmod(0o600)
        self.refuse(self.issue(), 'E_API_CONFLICT', 'key_material_lost')
        self.refuse(self.issue(self.open_signed('implementer')), 'E_API_AUTH', 'not_top_seat')
        self.refuse(self.issue(seat_address='elsewhere.implementer@project'),
                    'E_API_AUTH', 'not_top_seat')

        alternate = self.submit(self.planner, draft(to='platform.implementer',
            subject='Alternate seat boot'), 'alternate-seat')['relay_id']

        self.refuse(self.issue(seat_address='platform.implementer@project', boot_relay_id=alternate),
                    'E_API_CONFLICT', 'key_file_invalid')
        self.assertEqual(self.rows(), [(TARGET, self.key_id, None)])
        alternate_key = store_layout.key_path(self.root, read_fixture.PROJECT, ALTERNATE, self.key_id)
        self.assertFalse(alternate_key.parent.exists())

    def test_boot_file_read_line_reads_its_relay(self):
        self.setup_issue()
        self.success(self.issue())
        reader = self.sign_in_issued()
        command = shlex.split(self.boot_path().read_text().splitlines()[3])
        self.assertEqual(command[:2], ['adt', 'read'])
        receipt = self.success(self.read(reader, command[2]))
        self.assertEqual(receipt['relay_id'], self.boot)
        self.assertEqual(base64.b64decode(receipt['body_base64']), b'Read me by id\n')
        alternate = self.submit(self.planner, draft(to='platform.reviewer', subject='Not Boot'), 'other')
        self.assertNotEqual(self.success(self.read(reader, alternate['relay_id']))['relay_id'], self.boot)

    def test_opened_relay_still_read(self):
        self.start()
        planner, reader = self.open_signed('planner'), self.open_signed('implementer')
        rid = self.submit(planner, draft(to='platform.implementer', subject='Preserved'), 'preserved')['relay_id']
        first = self.success(self.read(reader, rid))
        with closing(store_layout.open_ledger(self.root, read_fixture.PROJECT)) as conn:
            with closing(conn.execute('SELECT opened_at FROM recipients WHERE relay_id=?'
                                      ' AND seat_id=?', (rid, 'implementer'))) as rows:
                self.assertIsNotNone(rows.fetchone()[0])
        repeated = self.success(self.read(reader, rid))
        self.assertEqual(repeated['relay_id'], rid)
        self.assertEqual(repeated['body_base64'], first['body_base64'])

    def test_boot_relay_live_cases(self):
        tools = Path(__file__).resolve().parents[2]
        bytecode = bytecode_state(tools)
        # The check is for the children's writes; this process writes none until the cleanup restores it.
        self.enterContext(patch.object(sys, 'dont_write_bytecode', True))
        older = self.setup_issue(older=25)
        self.success(self.issue())
        boot_lines = self.boot_path().read_text().splitlines()
        connect, read = (shlex.split(boot_lines[index]) for index in (2, 3))
        self.assertEqual(connect[:3], ['adt', 'connect', '--key'])
        self.assertEqual(read, ['adt', 'read', self.boot])
        home = self.base / 'home'
        home.mkdir(mode=0o700)
        temp = self.base / 'tmp'
        temp.mkdir(mode=0o700)

        def invoke(command, env):
            result = subprocess.run([sys.executable, '-B', str(tools / command[0]), *command[1:]],
                                    env=env, capture_output=True, timeout=BOOT_LIVE_STARTUP_TIMEOUT_S)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
            return result.stdout

        def markers(relay):
            def state(conn):
                with closing(conn.execute('SELECT delivered_at,opened_at FROM recipients'
                                          ' WHERE relay_id=? AND seat_id=?', (relay, TARGET))) as rows:
                    return rows.fetchone()
            return self.observe(state)

        def ring(session, expected, *, overflow=None, after=None):
            # The monitor's own children inherit this environment and must not write bytecode.
            env = {'HOME': str(home), 'TMPDIR': str(temp), 'PATH': os.defpath, 'ADT_HOST': 'codex',
                   'PYTHONDONTWRITEBYTECODE': '1', 'ADT_READY_FILE': str(self.ready.path),
                   'CODEX_THREAD_ID': session, 'CODEX_SESSION_ID': session}
            self.assertIn(f'connected as platform.reviewer in {read_fixture.PROJECT}:'.encode(),
                          invoke(connect, env))
            argv = [sys.executable, '-B', str(tools / 'adapters/relay-monitor.py'),
                    'follow', '--host', 'codex', '--session', session]
            with subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                pending = bytearray()
                def line():
                    deadline = time.monotonic() + BOOT_LIVE_STARTUP_TIMEOUT_S
                    while b'\n' not in pending:
                        delay = deadline - time.monotonic()
                        self.assertTrue(delay > 0 and select.select([proc.stdout], [], [], delay)[0],
                                        f'{session}: no next ring')
                        chunk = os.read(proc.stdout.fileno(), 4096)
                        self.assertTrue(chunk, f'{session}: monitor exited before its next ring')
                        pending.extend(chunk)
                    end = pending.index(b'\n')
                    result = bytes(pending[:end]).decode('utf-8')
                    del pending[:end + 1]
                    return result

                try:
                    for relay in expected:
                        actual = line()
                        self.assertTrue(actual.startswith(f'relay: {relay} from '), (relay, actual))
                    if overflow is not None:
                        self.assertEqual(line(), f'and {overflow} more — run adt connect --list')
                    if after is not None:
                        relay = after()
                        actual = line()
                        self.assertTrue(actual.startswith(f'relay: {relay} from '), (relay, actual))
                finally:
                    if proc.poll() is None:
                        proc.terminate()
                    try:
                        _, err = proc.communicate(timeout=BOOT_LIVE_STARTUP_TIMEOUT_S)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.communicate()
                        raise
                self.assertEqual(proc.returncode, 0, err.decode(errors='replace'))
            return env

        first = ring('provisioning-boot-first', older[:20], overflow=6)
        self.assertEqual(markers(self.boot), (None, None))
        first_read = invoke(read, first)
        self.assertTrue(first_read.endswith(b'Read me by id\n'), first_read)
        delivered, opened = markers(self.boot)
        self.assertIsNone(delivered)
        self.assertIsNotNone(opened)

        def following_relay():
            return self.submit(self.planner, draft(to='platform.reviewer',
                subject='After relaunch'), 'after-relaunch')['relay_id']

        # A new generation offers prior, still-unopened relays again.
        # The overflow shrinks from six to five because line 4 opened B.
        second = ring('provisioning-boot-relaunch', older[:20], overflow=5,
                      after=following_relay)
        self.assertEqual(markers(self.boot), (None, opened))
        self.assertEqual(invoke(read, second), first_read)
        self.assertEqual(markers(self.boot), (None, opened))
        written = bytecode_written(tools, bytecode)
        self.assertEqual(written, [], bytecode_message(written))

    def test_boot_relay_check_metadata_only(self):
        self.setup_issue()
        def snapshot(conn):
            with (closing(conn.execute('SELECT delivered_at,opened_at FROM recipients'
                                       ' WHERE relay_id=? AND seat_id=?', (self.boot, TARGET))) as recipient,
                  closing(conn.execute('SELECT * FROM seat_activity WHERE seat_id=?', (TARGET,))) as activity):
                return recipient.fetchone(), activity.fetchall()
        cc = self.submit(self.planner, draft(to='platform.implementer', cc='platform.reviewer'), 'cc')
        for relay_id in (cc['relay_id'], 'unknown'):
            self.refuse(self.issue(boot_relay_id=relay_id), 'E_API_CONFLICT', 'boot_relay_invalid')
        before = self.observe(snapshot)
        self.success(self.issue())
        self.assertEqual(self.observe(snapshot), before)

    def test_skill_form_refused(self):
        self.setup_issue()
        for value in ('with space:skill', 'p:skill\n', '..:skill'):
            with self.subTest(value=value):
                self.refuse(self.issue(skill=value), 'E_API_PROTOCOL', 'invalid_args')
                self.assertFalse(self.key_path().parent.exists())

    def test_provisioning_import_boundary_fresh_process(self):
        script = """import json, sys
sys.path.insert(0, sys.argv[1])
from relay_engine.api_platform import build_platform
from relay_engine.api_schema import export_schema
registry = build_platform().registry
assert 'seat.issue' in registry.operations
assert export_schema(registry, '3.0').canonical_bytes
print(json.dumps(sorted(sys.modules)))
"""
        tools = Path(__file__).resolve().parents[2]
        process = subprocess.run([sys.executable, '-I', '-B', '-c', script, str(tools)],
                                 capture_output=True, text=True, timeout=15)
        self.assertEqual(process.returncode, 0, process.stderr)
        imports = set(json.loads(process.stdout))
        self.assertTrue(imports.isdisjoint({'sqlite3', 'relay_engine.queries',
            'relay_engine.api_provisioning_service', 'relay_engine.store_layout'}))
