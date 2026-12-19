"""Exercise the checked launcher, guarded bridge and real Store on one scratch project."""
import base64
from contextlib import closing, contextmanager, ExitStack
from dataclasses import asdict
import itertools
import fcntl
from http.client import HTTPConnection
import importlib.util
import json
import os
from pathlib import Path
import select
import shutil
import signal
import socket as network
import stat
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from relay_engine import (
    api_client, api_operator_bridge, api_service, jcs, lifecycle_paths, queries, store_layout, submit,
)
from relay_engine.operator_queue import records
from relay_engine.tests import owner_home
from relay_engine.tests import test_api_service as service_fixture
from relay_engine.tests.test_api_service import P
from relay_engine.tests.test_submit import draft

setUpModule = owner_home.guard_module


ADMISSION_CEILING_SECONDS = 20
HOST_PROGRESS_CEILING_SECONDS = 60
TEST_PROGRESS_S = 60


def _absolute_child_environment(environment):
    if 'PYTHONPATH' in environment:
        environment['PYTHONPATH'] = os.pathsep.join(
            os.path.abspath(entry) for entry in environment['PYTHONPATH'].split(os.pathsep))
    return environment


@contextmanager
def _planted_sitecustomize(directory, source):
    planted = directory / 'sitecustomize.py'
    try:
        planted.write_text(source)
        yield
    finally:
        planted.unlink(missing_ok=True)


class _CheckpointSettleEntry:
    """Observe the fixture's entry in the installed child, including work before serve_forever."""

    def __init__(self, project, force_order):
        import threading
        from relay_engine import api_checkout, api_service

        self.done = threading.Event()
        self.parked = threading.Event()
        self.release = threading.Event()
        self.expired = threading.Event()
        wait_served = api_service._CheckoutSettle._wait_served
        settle = api_checkout.settle_owed_ends

        def observed_wait(worker, project_id):
            served = wait_served(worker, project_id)
            if project_id == project and not served:
                self.done.set()
            return served

        def observed_settle(port, project_id, **kwargs):
            if project_id != project:
                return settle(port, project_id, **kwargs)
            try:
                if force_order:
                    self.parked.set()
                    if not self.release.wait(60):
                        self.expired.set()
                        return ()
                return settle(port, project_id, **kwargs)
            finally:
                self.done.set()

        api_service._CheckoutSettle._wait_served = observed_wait
        api_checkout.settle_owed_ends = observed_settle

    def force_checkpoint_order(self, port, deadline):
        if not self.parked.wait(self.remaining(deadline)):
            raise AssertionError('checkout settle read did not arrive')
        settle_io = port.settle_private_io

        def close_writer(until, *, checkpoint=False):
            settled = settle_io(until, checkpoint=checkpoint)
            if checkpoint and settled and not self.release.is_set():
                # Without the fixture wait, finish the refused read before the reentry check.
                self.release.set()
                self.require_done(deadline)
            return settled

        port.settle_private_io = close_writer

    @staticmethod
    def remaining(deadline):
        import time
        return max(0, deadline - time.monotonic())

    def wait_before_capture(self, deadline):
        self.release.set()
        self.require_done(deadline)

    def require_done(self, deadline):
        if not self.done.wait(self.remaining(deadline)) or self.expired.is_set():
            raise AssertionError('checkout settle entry did not finish')


def _submit_checkpoint_fixture_operation(owner, deadline, submit_operation):
    from relay_engine import supervision

    while True:
        view = supervision.view_for(owner._delivery_store_id)
        if view is not None and any(
            row.name == 'xproject_sweep' and row.returned_ms is not None
            for row in view.status().workers
        ):
            return submit_operation()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError('checkpoint fixture start sweep did not return')
        time.sleep(min(0.01, remaining))


class _AbsoluteChildEnvironmentCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        home, _ = service_fixture.runtime_home(self)
        owner_home.fixture(self, home)
        # Resolve before a launch changes directories, including inherited launches.
        if 'PYTHONPATH' in os.environ:
            inherited = {'PYTHONPATH': os.environ['PYTHONPATH']}
            self.enterContext(patch.dict(os.environ, _absolute_child_environment(inherited)))


def notifier_eligible_on_host():
    import runpy

    adt = Path(__file__).resolve().parents[2] / 'adt'
    eligible = runpy.run_path(str(adt))['_notifier_eligible']
    return eligible(sys.platform, os.uname().machine)


class OperatorDaemonJoinTests(_AbsoluteChildEnvironmentCase):
    start = service_fixture.ApiServiceTests.start
    connect = service_fixture.ApiServiceTests.connect
    sign_in = service_fixture.ApiServiceTests.sign_in
    rows = service_fixture.ApiServiceTests.rows

    def setUp(self):
        super().setUp()
        service_fixture.ApiServiceTests.setUp(
            self, cli_serve=self._testMethodName == 'test_cli_bridge_publishes_and_retires_on_term')
        owner_home.fixture(self, self.home)
        self.service.bridge_port = 0
        self.service._notifier_mode = 'configured'
        env = patch.dict(os.environ, {'XDG_RUNTIME_DIR': ''})
        env.start()
        self.addCleanup(env.stop)
        self.assets = self.base / 'page'
        self.assets.mkdir()
        fixture = Path(__file__).with_name('console_page_walk') / 'smoke_page' / 'index.html'
        self.assets.joinpath('index.html').write_bytes(fixture.read_bytes())
        self.asset_patch = patch.object(api_operator_bridge, '_PAGE_DIRECTORY', self.assets)

    def request(self, origin, path, *, payload=None, headers=None):
        connection = HTTPConnection(urlsplit(origin).netloc, timeout=60)
        try:
            connection.request('GET' if payload is None else 'POST', path,
                               None if payload is None else jcs.jcs_encode(payload), headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def admitted_request(self, origin, path, daemon, root) -> tuple:
        # ready.json can be published before the bridge admits requests.
        # Until then the bridge closes connections without answering.
        started = time.monotonic()
        deadline = started + ADMISSION_CEILING_SECONDS
        closed_unanswered = 0

        def observation(outcome, **details):
            return json.dumps({
                'path': path,
                'outcome': outcome,
                'closed_unanswered': closed_unanswered,
                'elapsed_seconds': time.monotonic() - started,
                'service_exit': daemon.poll(),
                'locator_exists': (root / lifecycle_paths._LIVE_LOCATOR).exists(),
                **details,
            })

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.fail(observation('no response before the ceiling'))
            connection = HTTPConnection(urlsplit(origin).netloc, timeout=min(4, remaining))
            try:
                try:
                    try:
                        connection.connect()
                    except (ConnectionResetError, BrokenPipeError, TimeoutError):
                        # Keep the existing retry and timeout handling below.
                        raise
                    except OSError as error:
                        self.fail(observation('connect error', origin=origin, errno=error.errno))
                    connection.request('GET', path)
                    response = connection.getresponse()
                except (ConnectionResetError, BrokenPipeError):
                    closed_unanswered += 1
                except TimeoutError:
                    if time.monotonic() >= deadline:
                        self.fail(observation('attempt timed out at the ceiling'))
                    raise
                else:
                    with response:
                        if time.monotonic() >= deadline:
                            self.fail(observation('response after the ceiling'))
                        print(observation('response'))
                        return response.status, dict(response.getheaders()), response.read()
            finally:
                connection.close()
            time.sleep(max(0, min(0.05, deadline - time.monotonic())))

    def test_admitted_request_names_origin_on_connect_error(self):
        origin = 'http://127.0.0.1:43123'
        daemon = type('DaemonStub', (), {'poll': lambda self: None})()
        with (patch.object(HTTPConnection, 'connect',
                           side_effect=OSError(49, "Can't assign requested address")) as connect,
              self.assertRaises(self.failureException) as failed):
            self.admitted_request(origin, '/api/connect', daemon, self.base)
        connect.assert_called_once_with()
        observation = json.loads(str(failed.exception))
        self.assertEqual(observation.get('origin'), origin, observation)
        self.assertEqual(observation.get('errno'), 49, observation)

    def wait_until(self, observe, *, seconds=TEST_PROGRESS_S,
                   message='timed out waiting for durable state'):
        deadline = time.monotonic() + seconds
        while True:
            result = observe()
            if result:
                return result
            self.assertLess(time.monotonic(), deadline, message)
            time.sleep(0.05)

    def wait_for_host_progress(self, observe, what) -> object:
        started = time.monotonic()
        while True:
            outcome = observe()
            elapsed = time.monotonic() - started
            if outcome:
                print(json.dumps({'host_wait': {'what': what, 'elapsed_seconds': round(elapsed, 3)}}))
                return outcome
            if elapsed >= HOST_PROGRESS_CEILING_SECONDS:
                self.fail(f'host delay: {what} not reached after {elapsed:.1f} s '
                          f'(ceiling {HOST_PROGRESS_CEILING_SECONDS} s)')
            time.sleep(0.05)

    def _wait_with_marker_diagnostic(self, wait, observe, what, daemon, child_arg, drained):
        try:
            return wait()
        except self.failureException as failure:
            try:
                self._note_marker_timeout(failure, observe, what, daemon, child_arg, drained)
            except Exception as error:
                failure.add_note(f'marker timeout diagnostic unavailable: {error!r}')
            raise

    @staticmethod
    def _note_marker_timeout(failure, observe, what, daemon, child_arg, drained):
        started = time.monotonic()
        deadline = started + 30
        arrived = None
        known = {}
        custodian_arg = '--private-notifier-custodian'
        role = 'custodian' if child_arg == custodian_arg else 'notifier'

        def snapshot():
            result = {'daemon': {'pid': daemon.pid, 'alive': daemon.poll() is None}}
            try:
                rows = subprocess.run(
                    ['ps', '-axww', '-o', 'pid=,ppid=,stat=,command='],
                    capture_output=True, text=True, errors='replace', timeout=1, check=True)
            except (OSError, subprocess.SubprocessError) as error:
                return result | {'children': None, 'process_error': str(error)}
            processes = {}
            for line in rows.stdout.splitlines():
                fields = line.split(None, 3)
                if len(fields) == 4 and all(value.isdigit() for value in fields[:2]):
                    pid, ppid, state, command = fields
                    processes[int(pid)] = int(ppid), state, command
            family = {daemon.pid}
            while True:
                added = {pid for pid, (ppid, _, _) in processes.items() if ppid in family} - family
                if not added:
                    break
                family.update(added)
            for pid in family - {daemon.pid}:
                _, _, command = processes[pid]
                custodian = custodian_arg in command.split()
                if ((role == 'custodian' and custodian) or
                        (role == 'notifier' and not custodian and f' {child_arg} ' in f' {command} ')):
                    known[pid] = command
            result['children'] = [
                {'pid': pid, 'role': role, 'alive': pid in processes and processes[pid][2] == command
                 and not processes[pid][1].startswith('Z')}
                for pid, command in sorted(known.items())
            ]
            return result

        opening = None
        stderr_open = daemon.stderr is not None
        stderr_error = None
        while True:
            try:
                if arrived is None and observe():
                    arrived = round(time.monotonic() - started, 3)
            except OSError:
                pass
            try:
                if stderr_open and select.select([daemon.stderr], [], [], 0)[0]:
                    chunk = os.read(daemon.stderr.fileno(), 8192)
                    stderr_open = bool(chunk)
                    drained.extend(chunk)
            except (OSError, ValueError) as error:
                stderr_error = str(error)
                stderr_open = False
            if opening is None:
                opening = snapshot()
            left = deadline - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(0.05, left))
        failure.add_note(json.dumps({'marker_timeout': {
            'what': what, 'marker_after_timeout_seconds': arrived,
            'opening': opening, 'closing': snapshot(),
            'stderr_tail': bytes(drained[-4096:]).decode(errors='replace'),
            'stderr_error': stderr_error,
        }}))

    def test_timeout_diagnostic_keeps_the_original_failure(self):
        what = 'notifier program start after submit'
        original = None
        elapsed = 0.0

        def advance(seconds):
            nonlocal elapsed
            elapsed = round(elapsed + seconds, 8)

        def wait():
            nonlocal original
            try:
                return self.wait_for_host_progress(observe, what)
            except self.failureException as failure:
                original = failure
                raise

        def observe():
            return elapsed >= HOST_PROGRESS_CEILING_SECONDS + 3

        def processes(*args, **kwargs):
            return subprocess.CompletedProcess(
                args, 0, '42 1 S daemon\n43 42 S adt --private-notifier-custodian test-notifier\n'
                         '44 43 S python3 test-notifier\n', '')

        reader, writer = os.pipe()
        with os.fdopen(reader, 'rb') as stderr, os.fdopen(writer, 'wb') as source:
            source.write(b'earlier line\ndaemon tail\n')
            source.flush()
            daemon = type('DaemonStub', (), {'pid': 42, 'poll': lambda self: None})()
            daemon.stderr = stderr
            drained = bytearray()
            helper = getattr(self, '_wait_with_marker_diagnostic', None)
            self.assertIsNotNone(helper, 'The timeout diagnostic helper is missing.')
            with (patch.object(time, 'monotonic', lambda: elapsed),
                  patch.object(time, 'sleep', advance),
                  patch.object(subprocess, 'run', processes),
                  self.assertRaises(self.failureException) as failed):
                helper(wait, observe, what, daemon, 'test-notifier', drained)
        self.assertIs(failed.exception, original)
        self.assertEqual(str(failed.exception),
                         f'host delay: {what} not reached after 60.0 s (ceiling 60 s)')
        self.assertEqual(elapsed, 90.0)
        note = json.loads(original.__notes__[0])['marker_timeout']
        self.assertEqual(note['marker_after_timeout_seconds'], 3.0)
        self.assertEqual(note['opening']['daemon'], {'pid': 42, 'alive': True})
        self.assertEqual(note['closing']['children'],
                         [{'pid': 44, 'role': 'notifier', 'alive': True}])
        self.assertIn('daemon tail', note['stderr_tail'])
        self.assertEqual(drained, b'earlier line\ndaemon tail\n')

    def test_host_progress_wait_reports_host_delay_at_ceiling(self):
        what = 'never observed'
        ticks = 0
        observations = []

        def monotonic():
            return ticks * 0.05

        def advance(_seconds):
            nonlocal ticks
            ticks += 1

        def observe():
            observations.append(monotonic())
            return False

        with patch.object(time, 'monotonic', side_effect=monotonic), patch.object(
                time, 'sleep', side_effect=advance) as sleep:
            with self.assertRaisesRegex(AssertionError, (
                    r'^host delay: never observed not reached after 60\.0 s \(ceiling 60 s\)$')):
                self.wait_for_host_progress(observe, what)
        self.assertEqual(observations[-1], 60.0)
        self.assertEqual(sleep.call_count, 1200)
        self.assertTrue(all(call.args == (0.05,) for call in sleep.call_args_list))

    def check_assets(self, origin, directory):
        for route, filename, media in (
                ('/', 'index.html', 'text/html'), ('/page.css', 'page.css', 'text/css'),
                ('/page.js', 'page.js', 'text/javascript')):
            status, headers, body = self.request(origin, route)
            self.assertEqual((status, body), (200, directory.joinpath(filename).read_bytes()))
            self.assertTrue(headers['Content-Type'].startswith(media))
            self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')

    def browser_reply(self, module, launch, payload):
        script = """
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { chromium } = require(process.argv[1]);
(async () => {
  const { launch, payload } = JSON.parse(readFileSync(0, 'utf8'));
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(8000);
    await page.goto(launch);
    await page.getByRole('button', { name: 'Answer: Local decision' }).click();
    await page.getByRole('heading', { name: 'Local decision', level: 1 }).waitFor();
    await page.getByText('Can we proceed?', { exact: true }).waitFor();
    await page.getByText('from platform.planner', { exact: true }).waitFor();
    assert.equal(new URL(page.url()).hash, '');
    const reply = page.waitForResponse(response =>
      response.url().endsWith('/api/op/queue.answer') && response.request().method() === 'POST');
    await page.getByLabel('Your answer').fill(payload.answer.text);
    await page.getByRole('button', { name: 'Send answer' }).click();
    const response = await reply;
    const actual = response.request().postDataJSON();
    assert.deepEqual(actual, { ...payload, operation_key: actual.operation_key });
    assert.match(actual.operation_key, /^[0-9a-f]{32}$/);
    assert.equal(response.status(), 200);
    const answered = await response.json();
    assert.equal(answered.result.state, 'applying');
    await page.getByRole('heading', { name: 'Recorded answer' }).waitFor();
    await page.getByText('Answer delivered.', { exact: true }).waitFor();
    process.stdout.write(JSON.stringify(actual));
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
"""
        output = subprocess.check_output(
            ['node', '-e', script, module], input=json.dumps({'launch': launch, 'payload': payload}),
            text=True, timeout=60)
        return json.loads(output)

    def test_projects_without_pending_items_or_folders(self):
        from relay_engine import api_platform, api_registry
        from relay_engine.tests.test_console_page_fixture import validate_status
        from relay_engine.tests.wait_support import wait_until

        other, _ = service_fixture.ApiServiceTests._second_routed_project(self)
        assets = Path(api_operator_bridge.__file__).with_name('console_page')
        _, data = self.start()
        origin = data['bridge_origin']
        self.check_assets(origin, assets)
        cli = Path(__file__).resolve().parents[2] / 'adt'

        def launch():
            return subprocess.check_output(
                [str(cli), 'console', 'open', '--store-root', str(self.root), '--print'],
                text=True, timeout=TEST_PROGRESS_S).strip()

        headers = {'Origin': origin, 'Sec-Fetch-Site': 'same-origin', 'Content-Type': 'application/json'}
        code, session_headers, _ = self.request(
            origin, '/api/session', payload={'launch': launch().split('#launch=', 1)[1]}, headers=headers)
        self.assertEqual(code, 200)
        headers['Cookie'] = session_headers['Set-Cookie'].split(';', 1)[0]

        def read(route):
            code, _, body = self.request(origin, '/api/read/' + route, headers=headers)
            self.assertEqual(code, 200, route)
            return json.loads(body)['result']

        registry = api_platform.build_platform().registry
        observed = {}

        def both_served():
            result = read('engine.status')
            self.assertIsInstance(validate_status(registry, result), api_registry.ValidatedValue)
            rows = result['projects']
            self.assertCountEqual([(row['project_id'], row['name']) for row in rows],
                                  [(P, 'service'), (other, 'z-second')])
            observed.update({row['project_id']: row['state'] for row in rows})
            return rows if all(row['state'] == 'served' for row in rows) else None

        rows = wait_until(both_served, describe=lambda: observed)
        self.assertEqual(read('queue.list?scope=machine&state=pending&page_size=100')['items'], [])
        self.assertEqual(read('checkout.list')['checkouts'], [])
        print('P-1 HTTP half passed')
        module = os.environ.get('ADT_JOIN_PLAYWRIGHT')
        if not module:
            print('P-1 browser half not run')
            return

        script = """
const assert = require('node:assert/strict');
const { chromium } = require(process.argv[1]);
const { url, expected } = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
(async () => {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(60000);
    const writes = [];
    page.on('request', request => {
      const path = new URL(request.url()).pathname;
      if (path.startsWith('/api/op/') && path !== '/api/op/queue.allows') writes.push(path);
    });
    // Keep launch material out of navigation diagnostics.
    await page.goto(url).catch(() => { throw new Error('Disposable console navigation failed'); });
    const heading = name => page.getByRole('heading', { name, exact: true });
    await heading('Waiting for you · 0').waitFor();
    await page.getByText('No pending items.', { exact: true }).waitFor();
    assert.deepEqual(await page.locator('#queue-project option').allTextContents(), ['All projects']);
    await page.getByRole('button', { name: 'Projects', exact: true }).click();
    await heading('Registered folders: 0').waitFor();
    const projects = heading('Projects: ' + expected.length);
    assert.equal(await page.locator('.folders > section').count(), 1, 'Missing Projects section');
    await projects.waitFor();
    const table = projects.locator('..').getByRole('table');
    assert.deepEqual(await table.locator('tbody tr').evaluateAll(rows =>
      rows.map(row => Array.from(row.cells, cell => cell.textContent))), expected);
    assert.deepEqual(writes, []);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
"""
        expected = [[row['name'], row['state']] for row in rows]
        subprocess.run(['node', '-e', script, module], check=True, timeout=120, text=True,
                       input=json.dumps({'url': launch(), 'expected': expected}))
        print('P-1 browser half ran')

    def test_direct_notifier_records_supplied(self):
        self.service.queue_notifier = ('notify-send', self.fail)
        self.start()
        self.assertIsNone(self.service._notifier_custodian)
        self.assertEqual(self.service._owned_arm.owner.notifier, 'supplied')

    def test_real_guarded_reply(self):
        from threading import Event
        from relay_engine.operator_queue import notifier

        gate = Event()
        select_due = notifier.due_notifications

        def held_selection(conn, now_ms, limit):
            if not gate.wait(TEST_PROGRESS_S):
                raise TimeoutError('notification gate did not open')
            return select_due(conn, now_ms, limit)

        notes = []
        notifications = []
        convert = notifier.notification_argv

        def record(note, notifier):
            argv = convert(note, notifier)
            notes.append(((note.item_id, note.revision), argv.copy()))
            return argv

        def rows():
            return catalogue.read_catalogue(lambda conn: conn.execute(
                'SELECT item_id,revision,state FROM queue_notifications').fetchall())

        def notice_items():
            return catalogue.read_catalogue(lambda conn: conn.execute(
                "SELECT item_id,revision FROM queue_items WHERE kind='notice' AND subkind='bridge_refused'"
            ).fetchall())

        def diagnostics():
            return f'{notes=} callbacks={notifications} rows={rows()}'

        def wait_for(observe, label):
            try:
                return self.wait_until(observe, message=label)
            except AssertionError as error:
                self.fail(f'{error}: {diagnostics()}')

        def both_in(state):
            current = rows()
            return all((*key, state) in current for key in expected)

        self.enterContext(patch.object(notifier, 'due_notifications', held_selection))
        self.enterContext(patch.object(notifier, 'notification_argv', record))
        try:
            self.service.queue_notifier = ('notify-send', notifications.append)
            ready, data = self.start()
            origin = data['bridge_origin']
            cli = Path(__file__).resolve().parents[2] / 'adt'
            selected = subprocess.check_output(
                [str(cli), 'console', 'open', '--store-root', str(self.root), '--print'], timeout=TEST_PROGRESS_S)
            explicit = subprocess.check_output(
                [str(cli), 'console', 'open', '--ready', str(ready), '--print'], timeout=TEST_PROGRESS_S)
            self.assertTrue(selected.startswith(origin.encode() + b'/#launch='))
            self.assertEqual(selected, explicit)
            self.assertEqual(str(ready), lifecycle_paths.console_target(str(self.root)).ready_path)
            checked = api_client.ApiClient.open(api_client.read_ready_file(str(ready)))
            checked.close()

            build_assets = Path(api_operator_bridge.__file__).with_name('console_page')
            self.assertNotEqual((self.assets / 'index.html').read_bytes(),
                                (build_assets / 'index.html').read_bytes())
            with self.asset_patch:
                self.check_assets(origin, build_assets)
            self.check_assets(origin, build_assets)
            for target in ('/open.html', '/index.html', '/%70age.js'):
                self.assertNotEqual(self.request(origin, target)[0], 200)
            self.assertNotEqual(self.request(origin, '/', headers={'Host': 'invalid.test'})[0], 200)
            status, _, body = self.request(origin, '/api/connect?min_protocol=3.0&max_protocol=3.0')
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['result']['schema_digest'], data['schema_digest'])

            socket = self.connect(data)
            self.sign_in(socket)
            raw = draft(kind='QUESTION', to='operator', needs='answer', subject='Local decision', body='Can we proceed?\n')
            submitted = socket.call('relay.submit', {'draft_base64': base64.b64encode(raw).decode(),
                                                     'submission_key': 'question'})
            self.assertIn('result', submitted)
            question = submitted['result']['relay_id']

            headers = {'Origin': origin, 'Sec-Fetch-Site': 'same-origin', 'Content-Type': 'application/json'}
            launch = selected.decode().strip().split('#launch=', 1)[1]
            status, session_headers, body = self.request(origin, '/api/session', payload={'launch': launch},
                                                         headers=headers)
            self.assertEqual(status, 200)
            signed = {**headers, 'Cookie': session_headers['Set-Cookie'].split(';', 1)[0],
                      'X-ADT-CSRF': json.loads(body)['csrf_token']}
            catalogue = self.service.writer
            item = wait_for(lambda: catalogue.read_catalogue(lambda conn: conn.execute(
                'SELECT item_id,revision FROM queue_items WHERE source_relay_id=?', (question,)).fetchone()),
                'question item')
            notices = wait_for(notice_items, 'bridge refusal')
            self.assertEqual(len(notices), 1, diagnostics())
            expected = [tuple(item), tuple(notices[0])]
            wait_for(lambda: both_in('pending'), 'both notifications pending')
        finally:
            gate.set()
        wait_for(lambda: both_in('delivered'), 'both notifications delivered')
        self.assertEqual(len(notice_items()), 1, diagnostics())
        self.assertCountEqual([key for key, _ in notes], expected, diagnostics())
        self.assertEqual(notifications, [argv for _, argv in notes], diagnostics())
        self.assertEqual(len(notifications), 2, diagnostics())

        status, _, body = self.request(origin,
            '/api/read/queue.list?scope=machine&state=pending&kind=question&page_size=100', headers=signed)
        self.assertEqual(status, 200, body)
        self.assertEqual([row['item_id'] for row in json.loads(body)['result']['items']], [item[0]])
        status, _, body = self.request(origin,
            '/api/read/queue.get?item_id=' + item[0] + '&history_page_size=100', headers=signed)
        self.assertEqual(status, 200, body)
        view = json.loads(body)['result']['item']
        self.assertEqual((view['answer_to'], view['asking_seat_id']), ('platform.planner', 'planner'))
        self.assertIn('Can we proceed?', view['texts'])
        for suffix in ('&unexpected=yes', '&state_filter=pending', '&page_size=1'):
            status, _, _ = self.request(origin,
                '/api/read/queue.list?scope=machine&state=pending&kind=question&page_size=100' + suffix,
                headers=signed)
            self.assertNotEqual(status, 200)
        for size in ('0', '01', '1001', '1.5'):
            status, _, _ = self.request(origin, '/api/read/queue.list?scope=machine&page_size=' + size,
                                        headers=signed)
            self.assertNotEqual(status, 200)
        page = '/api/read/queue.list?scope=machine&state=pending&kind=question&page_size=1'
        another = socket.call('relay.submit', {'draft_base64': base64.b64encode(
            draft(kind='QUESTION', to='operator', needs='answer', body='Second question.\n',
                  bundle='second-question')).decode(), 'submission_key': 'another-question'})
        self.assertIn('result', another)
        other_question = another['result']['relay_id']
        self.wait_until(lambda: catalogue.read_catalogue(lambda conn: conn.execute(
            'SELECT item_id FROM queue_items WHERE source_relay_id=?', (other_question,)).fetchone()))
        status, _, body = self.request(origin, page, headers=signed)
        self.assertEqual(status, 200, body)
        first = json.loads(body)['result']
        self.assertEqual(first['items'][0]['source_relay_id'], question)
        self.assertTrue(first['continuation'])
        status, _, body = self.request(origin, page + '&continuation=' + first['continuation'], headers=signed)
        self.assertEqual(status, 200, body)
        second = json.loads(body)['result']
        self.assertEqual(second['items'][0]['source_relay_id'], other_question)
        self.assertIsNone(second['continuation'])

        payload = {'item_id': item[0], 'expected_revision': str(item[1]), 'operation_key': 'answer',
                   'answer': {'text': 'Proceed with the synthetic check.'}}

        def queue_snapshot():
            return catalogue.read_catalogue(lambda conn: tuple(conn.execute(
                'SELECT * FROM ' + name + ' ORDER BY rowid').fetchall()
                for name in ('queue_items', 'queue_answers', 'queue_events')))
        before = queue_snapshot()
        before_relays = self.rows('SELECT id FROM relays ORDER BY handle')
        status, _, _ = self.request(origin, '/api/op/queue.answer', payload=payload, headers=headers)
        self.assertEqual(status, 403)
        self.assertEqual(queue_snapshot(), before)
        self.assertEqual(self.rows('SELECT id FROM relays ORDER BY handle'), before_relays)
        self.assertEqual(socket.call('queue.answer', payload)['error']['cause']['kind'], 'not_signed_in')

        browser_module = os.environ.get('ADT_JOIN_PLAYWRIGHT')
        if browser_module:
            fresh_launch = subprocess.check_output(
                [str(cli), 'console', 'open', '--store-root', str(self.root), '--print'],
                text=True, timeout=TEST_PROGRESS_S).strip()
            payload = self.browser_reply(browser_module, fresh_launch, payload)
        else:
            status, _, body = self.request(origin, '/api/op/queue.answer', payload=payload, headers=signed)
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body)['result']['state'], 'applying')
        self.wait_until(lambda: catalogue.read_catalogue(lambda conn: conn.execute(
            "SELECT item_id FROM queue_items WHERE item_id=? AND state='resolved'", (item[0],)).fetchone()))
        history = '/api/read/queue.get?item_id=' + item[0] + '&history_page_size=1'
        status, _, body = self.request(origin, history, headers=signed)
        self.assertEqual(status, 200, body)
        first = json.loads(body)['result']
        self.assertEqual(first['events'][0]['event_kind'], 'raised')
        self.assertTrue(first['continuation'])
        status, _, body = self.request(origin, history + '&history_continuation=' + first['continuation'],
                                       headers=signed)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)['result']['events'][0]['event_kind'], 'answered')
        self.assertNotEqual(self.request(origin, history + '&continuation=value', headers=signed)[0], 200)
        replies = self.rows("SELECT id,parent_id FROM relays WHERE sender_special='operator'")
        self.assertEqual(len(replies), 1)
        reply, parent = replies[0]
        self.assertEqual(parent, question)
        self.assertEqual(self.rows('SELECT role,seat_id FROM recipients WHERE relay_id=?', (reply,)),
                         [('to', 'planner')])
        self.assertEqual(self.rows("SELECT answered_by FROM recipients WHERE relay_id=? AND special='operator'",
                                   (question,)), [(reply,)])
        ledger = store_layout.open_ledger(self.root, P)
        try:
            delivered = queries.read(ledger, reply, 'planner', self.service.clock())
            self.assertIn('Proceed with the synthetic check.', repr(delivered))
        finally:
            ledger.close()
        status, _, body = self.request(origin, '/api/op/queue.answer', payload=payload, headers=signed)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)['result']['replayed'], 'true')
        self.assertEqual(self.rows("SELECT id FROM relays WHERE sender_special='operator'"), [(reply,)])

        self.service.stop()
        self.assertFalse(ready.parent.exists())
        with self.assertRaises(OSError):
            self.request(origin, '/api/session', headers=signed)

    def test_stable_collision_preserves_existing_directory(self):
        store_id = store_layout.read_store_id(self.root)
        runtime = lifecycle_paths.create_runtime_dir(store_id, platform=os.sys.platform,
                                                     environ=os.environ, home=str(self.home))
        sentinel = runtime / 'ready.json'
        sentinel.write_text('unowned')
        with self.assertRaisesRegex(self.m.ServiceStartRefused, 'runtime_dir_unsafe'):
            self.service.start()
        self.assertEqual(sentinel.read_text(), 'unowned')
        self.assertIsNone(self.service.writer)

    def test_cli_bridge_publishes_and_retires_on_term(self):
        cli = Path(__file__).resolve().parents[2] / 'adt'
        program = self.base / 'terminal-notifier'
        program.write_text('#!/bin/sh\nexit 0\n')
        program.chmod(0o700)
        with service_fixture.private_idle(self.admitted) as (idle_fd, environment), subprocess.Popen(
            [str(cli), 'engine', 'serve', '--store-root', str(self.root),
             '--seal-root', str(self.root.with_name(self.root.name + '-seal')), '--bridge-port', '0', '--terminal-notifier', str(program)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment, pass_fds=(idle_fd,),
        ) as daemon:
            try:
                target = self.wait_for_host_progress(lambda: self.live_target(self.root),
                                                     'service discovery after cold start')
                ready = Path(target.ready_path)
                self.wait_until(ready.exists)
                origin = json.loads(ready.read_text())['bridge_origin']
                self.assertTrue(ready.with_name('open.html').is_file())
                self.assertEqual(self.request(origin, '/')[0], 200)
                with network.socket(network.AF_UNIX, network.SOCK_STREAM) as peer:
                    peer.settimeout(60)
                    peer.connect(str(ready.with_name('api.sock')))
                    started = time.monotonic()
                    daemon.send_signal(signal.SIGTERM)
                    _, stderr = daemon.communicate(timeout=60)
                    self.assertEqual(daemon.returncode, 75, stderr)
                    self.assertLess(time.monotonic() - started, 3, f'daemon stderr={stderr!r}')
                    self.assertEqual(peer.recv(1), b'')
                self.assertFalse(ready.parent.exists())
                with self.assertRaises(OSError):
                    self.request(origin, '/')
            finally:
                if daemon.poll() is None:
                    daemon.kill()
                    daemon.communicate(timeout=3)

    def live_target(self, root):
        target = lifecycle_paths.console_target(str(root))
        return target if isinstance(target, lifecycle_paths.ConsoleTarget) else None

    def install_candidate(self):
        checker_path = Path(__file__).resolve().parents[2] / 'check-generate-plugins.py'
        spec = importlib.util.spec_from_file_location('check_generate_plugins', checker_path)
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)
        return checker.install_tier('adt-orchestrator', self.base / 'installed') / 'tools' / 'adt'

    def test_installed_cli_delivers_and_reaps_held_notifier_on_term(self):
        launcher = self.install_candidate()
        cases = ('ordinary', 'finishing', 'commit_permitted', 'held')
        qualified = notifier_eligible_on_host()
        if not qualified:
            cases = ('unsupported',)

        for phase in cases:
            with self.subTest(phase=phase):
                self.check_installed_notifier_arm(launcher, phase)
        if qualified:
            for phase in ('pre_ready', 'before_final', 'overlap', 'late_invocation', 'late_return'):
                with self.subTest(phase=phase):
                    self.check_installed_custody_discriminator(launcher, phase)

    def test_installed_notifier_start_timeout_names_the_subtest_phase(self):
        launcher = self.install_candidate()
        wait_for_progress = self.wait_for_host_progress
        note_timeout = self._note_marker_timeout
        write_text = Path.write_text

        def short_notifier(path, data, *args, **kwargs):
            # No notifier may outlive the deliberately failed arm.
            if path == self.base / phase / 'terminal-notifier':
                data = '#!/bin/sh\nexit 0\n'
            return write_text(path, data, *args, **kwargs)

        def force_timeout(_observe, what):
            with patch.object(time, 'monotonic', side_effect=(0, HOST_PROGRESS_CEILING_SECONDS)):
                return wait_for_progress(lambda: False, what)

        def capture_note(*args):
            with patch.object(time, 'monotonic', side_effect=itertools.count(0, 31)):
                return note_timeout(*args)

        for phase in ('held', 'ordinary'):
            with self.subTest(phase=phase):
                with (patch.object(Path, 'write_text', short_notifier),
                      patch.object(self, 'wait_for_host_progress', side_effect=force_timeout),
                      patch.object(self, '_note_marker_timeout', side_effect=capture_note),
                      self.assertRaises(self.failureException) as failed):
                    self.check_installed_notifier_arm(launcher, phase)
                what = f'notifier program start after submit ({phase})'
                lines = traceback.format_exception_only(failed.exception)
                self.assertEqual(lines[0], f'AssertionError: host delay: {what} not reached '
                                 f'after {HOST_PROGRESS_CEILING_SECONDS:.1f} s '
                                 f'(ceiling {HOST_PROGRESS_CEILING_SECONDS} s)\n')
                if phase == 'held':
                    self.assertEqual(json.loads(lines[1])['marker_timeout']['what'], what)
                else:
                    self.assertEqual(len(lines), 1)

    def verify_custodian_inventory(self, custodian, foreground, root, runtime):
        if sys.platform == 'darwin':
            files = subprocess.check_output(['/usr/sbin/lsof', '-Ffatn', '-p', str(custodian)],
                                            text=True, timeout=60)
            self.assertEqual(files.splitlines().count('tPIPE'), 1, files)
            self.assertEqual(files.splitlines().count('tunix'), 1, files)
            self.assertNotIn(str(root), files)
            self.assertNotIn(str(runtime), files)
            # Darwin lsof omits PIPE access. READY requires F_GETFL read-only
            # verification in the installed custodian.
            return

        def inventory(pid):
            proc = Path('/proc') / str(pid)
            records = []
            for fd in (proc / 'fd').iterdir():
                try:
                    name = os.readlink(fd)
                    lines = (proc / 'fdinfo' / fd.name).read_text().splitlines()
                except FileNotFoundError:
                    continue
                flags = next(int(line.split()[1], 8) for line in lines if line.startswith('flags:'))
                records.append((fd.name, name, flags))
            return records

        def settled_inventory():
            descriptors = [(fd, name, flags) for fd, name, flags in inventory(custodian) if int(fd) > 2]
            if len(descriptors) == 2 and all(flags & os.O_CLOEXEC for _, _, flags in descriptors):
                return descriptors
            return None

        # pass_fds makes the two descriptors inheritable for exec. Observe
        # them after the custodian restores CLOEXEC and while READY is parked.
        descriptors = self.wait_until(settled_inventory)
        self.assertEqual(len(descriptors), 2, descriptors)
        read_pipe, = [(name, flags) for _, name, flags in descriptors if name.startswith('pipe:')]
        self.assertEqual(read_pipe[1] & os.O_ACCMODE, os.O_RDONLY)
        self.assertTrue(read_pipe[1] & os.O_NONBLOCK)
        self.assertTrue(read_pipe[1] & os.O_CLOEXEC)
        self.assertEqual(sum(name.startswith('socket:') for _, name, _ in descriptors), 1)
        writes = [name for _, name, flags in inventory(foreground)
                  if name == read_pipe[0] and flags & os.O_ACCMODE == os.O_WRONLY]
        self.assertEqual(writes, [read_pipe[0]])

    def check_installed_notifier_arm(self, launcher, phase):
        arm = self.base / phase
        arm.mkdir()
        root = arm / 'store'
        keys = {}

        def seed(path):
            service_fixture.seed_service_store(path, keys, itertools.count(10000))
            with closing(store_layout.open_catalogue(path)) as catalogue, catalogue:
                catalogue.execute('INSERT INTO queue_notifier_health VALUES (1,2,7)').close()

        admission = service_fixture.admitted_store_fixture(
            root, P, project_name='service', seed=seed, seal_root=root.with_name(root.name + '-seal'))
        home = arm / 'home'
        home.mkdir(mode=0o700)
        program = arm / 'terminal-notifier'
        started = arm / 'child.json'
        parked = arm / 'parked'
        release = arm / 'release'
        waiter = arm / 'waiter'
        program.write_text(f"""#!{sys.executable}
import json, os, pathlib, signal, sys, time
if {phase!r} == 'held':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
fds = []
for fd in range(3, 256):
    try:
        os.fstat(fd)
    except OSError:
        continue
    fds.append(fd)
path = pathlib.Path({str(started)!r})
path.with_suffix('.tmp').write_text(json.dumps([os.getpid(), os.getppid(), sys.argv[1:], fds]))
path.with_suffix('.tmp').replace(path)
if {phase!r} == 'held':
    time.sleep(600)
""")
        program.chmod(0o700)

        def snapshot(relay_id, *, stopped=False):
            catalogue = (store_layout.open_catalogue(root, kind='isolated') if stopped else
                         store_layout.open_catalogue_readonly(root))
            try:
                row = records._one(catalogue,
                    'SELECT n.item_id,n.revision,n.state,n.attempts,n.next_attempt_at_ms,n.last_error_class '
                    'FROM queue_notifications n JOIN queue_items i ON i.item_id=n.item_id '
                    'WHERE i.source_relay_id=?', (relay_id,))
                health = records._one(catalogue, 'SELECT * FROM queue_notifier_health')
                return tuple(row) if row is not None else None, tuple(health)
            finally:
                catalogue.close()

        args = ['engine', 'serve', '--store-root', str(root),
                '--seal-root', str(root.with_name(root.name + '-seal')), '--bridge-port', '0',
                '--terminal-notifier', str(program)]
        environment = {'HOME': str(home), 'TMPDIR': str(self.temp), 'PYTHONDONTWRITEBYTECODE': '1'}
        command = [sys.executable, str(launcher), *args]
        if phase in {'finishing', 'commit_permitted'}:
            fixture = f"""
import os, pathlib, runpy, sys, threading, time
sys.path.insert(0, {str(launcher.parent)!r})
from relay_engine.api_writer import StoreWriter
from relay_engine.operator_queue import notifier
target = {phase!r}
parked = pathlib.Path({str(parked)!r})
release = pathlib.Path({str(release)!r})
waiter = pathlib.Path({str(waiter)!r})
receipt = threading.local()
old_delivered = notifier.notify_delivered
old_phase = StoreWriter._phase
old_submit = StoreWriter.submit_declared
def delivered(conn, note, now):
    receipt.active = True
    return old_delivered(conn, note, now)
def checkpoint(self, phase):
    if phase == target and getattr(receipt, 'active', False):
        receipt.active = False
        parked.touch()
        until = time.monotonic() + 60
        while not release.exists() and time.monotonic() < until:
            time.sleep(0.01)
    return old_phase(self, phase)
def submit(self, job):
    value = old_submit(self, job)
    if threading.current_thread().name == 'adt-queue-notify' and value.fault:
        waiter_temp = waiter.with_name(f'waiter.{{os.getpid()}}.{{threading.get_ident()}}.tmp')
        waiter_temp.write_text(value.fault)
        os.replace(waiter_temp, waiter)
    return value
notifier.notify_delivered = delivered
StoreWriter._phase = checkpoint
StoreWriter.submit_declared = submit
sys.argv = { [str(launcher), *args]!r}
runpy.run_path(sys.argv[0], run_name='__main__')
"""
            command = [sys.executable, '-c', fixture]

        with (service_fixture.private_idle(admission, environment) as (idle_fd, child_env),
              subprocess.Popen(command, cwd=arm, env=child_env, pass_fds=(idle_fd,), start_new_session=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE) as daemon):
            try:
                store_id = admission.idle.store
                ready = Path(lifecycle_paths.ready_file_path(
                    store_id, platform=sys.platform, environ=environment, home=str(home)))
                self.wait_until(ready.exists)
                data = json.loads(ready.read_bytes())
                origin = data['bridge_origin']
                discovery = self.admitted_request(
                    origin, '/api/connect?min_protocol=3.0&max_protocol=3.0', daemon, root)
                self.assertEqual(discovery[0], 200)
                self.assertEqual(json.loads(discovery[2])['result']['schema_digest'], data['schema_digest'])
                peer = self.connect(data)

                self.sign_in(peer, keys=keys)
                raw = draft(kind='QUESTION', to='operator', needs='answer', subject='Local decision',
                            body='Can we proceed?\n')
                reply = peer.call('relay.submit', {'draft_base64': base64.b64encode(raw).decode(),
                                                   'submission_key': 'question'})
                self.assertIn('result', reply)
                question = reply['result']['relay_id']
                self.wait_until(lambda: snapshot(question)[0])
                expected_row = 'pending'
                expected_status = 75 if phase in {'finishing', 'commit_permitted', 'held'} else 0
                if phase == 'unsupported':
                    before = snapshot(question)
                    time.sleep(1.2)
                    self.assertEqual(snapshot(question), before)
                    self.assertFalse(started.exists())
                else:
                    what = f'notifier program start after submit ({phase})'
                    if phase == 'held':
                        self._wait_with_marker_diagnostic(
                            lambda: self.wait_for_host_progress(started.exists, what),
                            started.exists, what, daemon, str(program), bytearray())
                    else:
                        self.wait_for_host_progress(started.exists, what)
                    pid, custodian, argv, inherited = json.loads(started.read_bytes())
                    self.assertNotEqual(custodian, daemon.pid)
                    self.assertEqual(inherited, [])
                    self.assertEqual(argv, ['-title', '\\service: platform.planner', '-message', '\\Local decision'])
                    if phase == 'ordinary':
                        expected_row = 'delivered'
                        self.wait_until(lambda: snapshot(question)[0][2] == expected_row)
                    elif phase == 'held':
                        os.kill(pid, 0)
                        self.verify_custodian_inventory(custodian, daemon.pid, root, ready.parent)
                        print(json.dumps({'custodian': custodian, 'pipe_read_only': True,
                                          'private_control_only': True, 'helper_inherited_fds': inherited}))
                    else:
                        self.wait_until(parked.exists)
                        expected_row = 'delivered' if phase == 'commit_permitted' else 'pending'

                with (root / 'api-service.lock').open('r+b') as witness:
                    held = os.fstat(witness.fileno())
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(witness, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    sent = time.monotonic()
                    if phase == 'held':
                        self.assertNotEqual(os.getpgid(custodian), os.getpgid(daemon.pid))
                        os.killpg(daemon.pid, signal.SIGTERM)
                    else:
                        daemon.send_signal(signal.SIGTERM)
                    if phase in {'finishing', 'commit_permitted'}:
                        self.wait_until(waiter.exists)
                        fault = 'stop_commit_unknown' if phase == 'commit_permitted' else 'stop_unwritten'
                        self.assertEqual(waiter.read_text(), fault)
                        release.touch()
                    _, stderr = daemon.communicate(timeout=60)
                    elapsed = time.monotonic() - sent
                    self.assertEqual(daemon.returncode, 75, stderr)
                    self.assertLess(elapsed, 2 if expected_status == 0 else 5, f'daemon stderr={stderr!r}')
                    fcntl.flock(witness, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    after = (root / 'api-service.lock').stat()
                    self.assertEqual((after.st_dev, after.st_ino), (held.st_dev, held.st_ino))
                if expected_status == 0:
                    self.assertFalse(ready.parent.exists())
                if phase != 'unsupported':
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                row, _ = snapshot(question, stopped=True)
                self.assertEqual(row[1:4], (1, expected_row, 0))
                print(json.dumps({'installed': phase, 'build': data['build_id'], 'durable_row': expected_row,
                                  'status': expected_status, 'term_seconds': round(elapsed, 3),
                                  'same_inode_return': True}))
            finally:
                release.touch()
                if daemon.poll() is None:
                    daemon.kill()
                    daemon.communicate(timeout=3)


    def check_installed_custody_discriminator(self, launcher, phase):
        arm = self.base / phase
        arm.mkdir()
        root = arm / 'store'
        keys = {}

        def seed(path):
            service_fixture.seed_service_store(path, keys, itertools.count(10000))
            with closing(store_layout.open_catalogue(path)) as catalogue, catalogue:
                catalogue.execute('INSERT INTO queue_notifier_health VALUES (1,2,7)').close()

        admission = service_fixture.admitted_store_fixture(
            root, P, project_name='service', seed=seed, seal_root=root.with_name(root.name + '-seal'))
        home = arm / 'home'
        home.mkdir(mode=0o700)
        program = arm / 'terminal-notifier'
        program.write_text(f"""#!{sys.executable}
import signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
time.sleep(600)
""")
        program.chmod(0o700)
        parked, release = arm / 'parked', arm / 'release'
        issued, reaped = arm / 'issued', arm / 'reaped'
        custodian_reaped = arm / 'custodian-reaped'
        custodian_ready = arm / 'custodian_ready'
        retiring, claimed, eof = arm / 'retiring', arm / 'claimed', arm / 'eof'
        after_exit = arm / 'after-exit'
        early = phase in {'pre_ready', 'before_final'}
        marker = arm / ('stop_entered' if phase == 'pre_ready' else 'retired')
        parked_exit = arm / 'parked_exit'
        custodian_identity = arm / 'custodian_identity'
        issued_identity = arm / 'issued_identity'

        def atomic_write(path, data):
            temporary = path.with_suffix('.tmp')
            temporary.write_text(data)
            os.replace(temporary, path)

        def read_optional(path):
            try:
                return path.read_text()
            except FileNotFoundError:
                return None

        def stop_facts(sent, end):
            marker_seconds = time.monotonic() - sent
            exit_record = read_optional(parked_exit)
            return {
                'marker': marker.exists(),
                'wait_end': end,
                'parked_entry_pid': parked_entry_pid,
                'release_text': read_optional(release),
                'parked_exit': json.loads(exit_record) if exit_record is not None else None,
                'daemon_status': daemon.poll(),
                'elapsed_seconds': round(marker_seconds, 3),
            }

        def departed(identity, label, *, pending=False):
            self.assertIsNotNone(identity, f'missing {label} identity')
            self.assertIsInstance(identity.get('birth'), str, f'unverified {label} birth')
            self.assertTrue(identity['birth'], f'empty {label} birth')
            pid = identity.get('pid')
            self.assertTrue(type(pid) is int and pid > 0, f'invalid {label} PID')
            try:
                observed, _ = lifecycle_paths._native_identity(pid)
            except (OSError, ValueError) as error:
                # Distinguish a departed PID from a live PID whose birth cannot be read.
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return 'gone'
                self.fail(f'unverified {label} PID {pid}: {error}')
            if observed == identity['birth']:
                if pending:
                    return None
                self.fail(f'{label} PID {pid} survived with matching birth')
            return 'different-birth'

        def cleanup_facts(daemon, observed_stop, stderr):
            self.assertIsNotNone(daemon.returncode, f'daemon was not reaped; stderr={stderr!r}')
            saved = read_optional(custodian_identity)
            custody = json.loads(saved) if saved is not None else None
            self.assertIsNotNone(custody, 'missing custodian identity')
            self.assertTrue(release.exists(), 'cleanup attempted before release')
            departure_started = time.monotonic()
            try:
                outcome = self.wait_for_host_progress(lambda: departed(custody, 'custodian', pending=True),
                                                      'custodian departure after release')
            except AssertionError as error:
                self.fail(f'{error}; custodian PID {custody.get("pid")} birth {custody.get("birth")}')
            departure_seconds = time.monotonic() - departure_started
            self.assertLess(departure_seconds, HOST_PROGRESS_CEILING_SECONDS,
                            f'custodian departure was not observed within the ceiling: {custody!r}')
            self.assertIn(outcome, ('gone', 'different-birth'))
            record = {'installed_custody_cleanup': phase, 'daemon_pid': daemon.pid,
                      'daemon_status': daemon.returncode, 'custodian': custody,
                      'custodian_outcome': outcome, 'departure_seconds': round(departure_seconds, 3)}
            issued_pid = read_optional(issued)
            record['notifier'] = None
            if issued_pid is not None:
                exit_code = read_optional(reaped)
                if exit_code is not None:
                    record['notifier'] = {'pid': int(issued_pid), 'reaped': int(exit_code)}
                else:
                    saved = read_optional(issued_identity)
                    identity = json.loads(saved) if saved is not None else None
                    self.assertIsNotNone(identity, 'missing issued notifier identity')
                    self.assertEqual(identity['pid'], int(issued_pid))
                    record['notifier'] = {**identity, 'outcome': departed(identity, 'notifier')}

            saved_exit = read_optional(parked_exit)
            parked_outcome = json.loads(saved_exit) if saved_exit is not None else None
            cleaned_release = {'exit': 'release', 'release_text': ''}
            fallback = {'exit': 'deadline', 'release_text': None}
            record['parked_exit'] = parked_outcome
            if observed_stop is not None and observed_stop['marker']:
                self.assertEqual(parked_outcome, {'exit': 'release', 'release_text': 'after-marker'})
            elif observed_stop is not None:
                self.assertIsNone(observed_stop['release_text'], 'release existed before cleanup')
                self.assertIn(observed_stop['parked_exit'], (None, cleaned_release, fallback))
                end = observed_stop['wait_end']
                self.assertIn(end, ('daemon-exit', 'ceiling'))
                before_status = observed_stop['daemon_status']
                if end == 'daemon-exit':
                    self.assertIsNotNone(before_status, 'daemon exit was not observed before cleanup')
                    self.assertEqual(before_status, daemon.returncode, f'daemon stderr={stderr!r}')
                if phase == 'before_final':
                    self.assertIn(parked_outcome, (cleaned_release, fallback))
                elif saved_exit is None:
                    self.assertEqual(end, 'daemon-exit', 'parked exit missing without foreground exit')
                    self.assertEqual(before_status, 75,
                                     f'parked exit missing without foreground cutoff status; stderr={stderr!r}')
                    self.assertEqual(observed_stop['parked_entry_pid'], custody['pid'],
                                     'foreground was not observed parked on the recorded custodian')
                    self.assertFalse(custodian_reaped.exists(), 'foreground recorded a custodian reap')
                    record['parked_end'] = 'foreground_cutoff'
                    record['custodian_reaped_present'] = False
                else:
                    allowed = (cleaned_release, fallback) if end == 'ceiling' else (fallback,)
                    self.assertIn(parked_outcome, allowed)
                    if end == 'ceiling' and parked_outcome == cleaned_release:
                        self.assertIsNone(before_status, 'daemon already exited at ceiling capture')
            return record

        # The test hook loads in the actual installed launcher processes. It
        # parks the specified boundary without changing any shipped bytes.
        plant_source = f"""
import json, os, pathlib, socket, subprocess, sys, threading, time
phase = {phase!r}
parked = pathlib.Path({str(parked)!r})
release = pathlib.Path({str(release)!r})
issued = pathlib.Path({str(issued)!r})
reaped = pathlib.Path({str(reaped)!r})
custodian_reaped = pathlib.Path({str(custodian_reaped)!r})
retiring = pathlib.Path({str(retiring)!r})
claimed = pathlib.Path({str(claimed)!r})
eof = pathlib.Path({str(eof)!r})
after_exit = pathlib.Path({str(after_exit)!r})
early = {early!r}
marker = pathlib.Path({str(marker)!r})
parked_exit = pathlib.Path({str(parked_exit)!r})
custodian_identity = pathlib.Path({str(custodian_identity)!r})
issued_identity = pathlib.Path({str(issued_identity)!r})
publish_marker = True
if early:
    sys.path.insert(0, {str(launcher.parent)!r})
    from relay_engine.lifecycle_paths import _native_identity
def atomic_write(path, data):
    temporary = path.with_suffix(f'.{{os.getpid()}}.{{threading.get_ident()}}.tmp')
    temporary.write_text(data)
    os.replace(temporary, path)
def record_identity(path, pid):
    birth, _ = _native_identity(pid)
    atomic_write(path, json.dumps(dict(pid=pid, birth=birth)))
def wait_for(path):
    deadline = time.monotonic() + 60
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    return 'release' if path.exists() else 'deadline'
def park(value):
    parked.write_text(str(value))
    outcome = wait_for(release)
    if early:
        release_text = release.read_text() if outcome == 'release' else None
        if phase == 'pre_ready' and release_text == 'after-marker' and not marker.exists():
            raise AssertionError('foreground released before stop marker')
        atomic_write(parked_exit, json.dumps(dict(exit=outcome, release_text=release_text)))
def native(argv, **kwargs):
    if phase == 'late_invocation':
        park('before invocation')
    child = original_popen(argv, **kwargs)
    issued.write_text(str(child.pid))
    if early:
        record_identity(issued_identity, child.pid)
    for name in ('poll', 'wait'):
        method = getattr(child, name)
        def capture(*args, base=method, **kwargs):
            result = base(*args, **kwargs)
            if child.returncode is not None:
                reaped.write_text(str(child.returncode))
            return result
        setattr(child, name, capture)
    if phase == 'late_return':
        park('after invocation')
    return child
original_popen = subprocess.Popen
if len(sys.argv) == 6 and sys.argv[1] == '--private-notifier-custodian':
    if early:
        record_identity(custodian_identity, os.getpid())
    if phase == 'pre_ready':
        channel = int(sys.argv[4])
        sendall = socket.socket.sendall
        def observe_ready(sock, data, *args, **kwargs):
            result = sendall(sock, data, *args, **kwargs)
            if sock.fileno() == channel and json.loads(data).get('kind') == 'ready':
                atomic_write(pathlib.Path({str(custodian_ready)!r}), 'sent')
            return result
        socket.socket.sendall = observe_ready
    if phase in ('late_invocation', 'late_return'):
        subprocess.Popen = native
    elif phase in ('before_final', 'overlap', 'first_read'):
        gate = int(sys.argv[3])
        reads = 0
        read = os.read
        def final_read(fd, size):
            global reads
            if fd == gate:
                reads += 1
                if phase == 'first_read' and reads == 1:
                    park('before first claim')
                if phase == 'overlap':
                    if reads == 1:
                        park('before claim')
                        try:
                            return read(fd, size)
                        except BlockingIOError:
                            claimed.touch()
                            raise
                    if reads == 2:
                        wait_for(after_exit)
                elif reads == 2:
                    park('final check')
                result = read(fd, size)
                if not result:
                    eof.touch()
                return result
            return read(fd, size)
        os.read = final_read
        subprocess.Popen = native
elif len(sys.argv) > 2 and sys.argv[1:3] == ['engine', 'serve']:
    sys.path.insert(0, {str(launcher.parent)!r})
    from relay_engine.api_service import ApiService
    serve_forever = ApiService.serve_forever
    def serve_after_fixture_join(self):
        outcome = self._join_tickets[{P!r}].wait(time.monotonic() + 60)
        if outcome.state != 'served':
            raise AssertionError(f'notifier fixture join: {{outcome.state}} ({{outcome.cause}})')
        return serve_forever(self)
    ApiService.serve_forever = serve_after_fixture_join
    if phase == 'pre_ready':
        from relay_engine.api_service import _ForegroundEpoch
        marker_lock = threading.Lock()
        marker_written = False
        def publish_once(epoch):
            global marker_written
            with marker_lock:
                if publish_marker and not marker_written:
                    atomic_write(marker, json.dumps(dict(admission_closed=epoch.admission_closed,
                                                         attempt=epoch.attempt is not None)))
                    marker_written = True
                    # Release here so the test's marker poll cannot delay the stop.
                    atomic_write(release, 'after-marker')
        enter_stop = _ForegroundEpoch.enter_stop
        def observe_stop(self):
            result = enter_stop(self)
            publish_once(self)
            return result
        _ForegroundEpoch.enter_stop = observe_stop
        observed_signal = _ForegroundEpoch._observed_signal
        def observe_signal(self, now):
            observed_signal(self, now)
            threading.Thread(target=publish_once, args=(self,), daemon=True).start()
        _ForegroundEpoch._observed_signal = observe_signal
        def start_custodian(argv, **kwargs):
            child = original_popen(argv, **kwargs)
            if '--private-notifier-custodian' in argv:
                wait = child.wait
                def capture_wait(*args, **kwargs):
                    status = wait(*args, **kwargs)
                    custodian_reaped.write_text(json.dumps([child.pid, status]))
                    return status
                child.wait = capture_wait
                park(child.pid)
            return child
        subprocess.Popen = start_custodian
    elif phase == 'before_final':
        from relay_engine.api_service import _NotifierGate
        retire = _NotifierGate.retire
        def observe_retire(self):
            result = retire(self)
            if publish_marker and self.released:
                atomic_write(marker, 'retired')
            return result
        _NotifierGate.retire = observe_retire
        sendall = socket.socket.sendall
        def leave_stop_unread(self, data, *args):
            if b'"kind":"stop"' not in data:
                return sendall(self, data, *args)
        socket.socket.sendall = leave_stop_unread
    elif phase == 'overlap':
        sys.path.insert(0, {str(launcher.parent)!r})
        from relay_engine.api_service import _NotifierGate
        def park_retirement(self):
            retiring.touch()
            threading.Event().wait()
        _NotifierGate.retire = park_retirement
    elif phase in ('late_invocation', 'late_return'):
        sys.path.insert(0, {str(launcher.parent)!r})
        from relay_engine.api_service import ApiService
        def park_before_control_stop(self, attempt):
            threading.Event().wait()
        ApiService._stop_owned = park_before_control_stop
"""
        env = {'HOME': str(home), 'TMPDIR': str(self.temp), 'PYTHONDONTWRITEBYTECODE': '1',
               'PYTHONPATH': str(arm)}
        command = [sys.executable, str(launcher), 'engine', 'serve', '--store-root', str(root),
                   '--seal-root', str(root.with_name(root.name + '-seal')), '--bridge-port', '0', '--terminal-notifier', str(program)]
        with (_planted_sitecustomize(arm, plant_source),
              service_fixture.private_idle(admission, env) as (idle_fd, child_env),
              subprocess.Popen(command, cwd=arm, env=child_env, pass_fds=(idle_fd,), start_new_session=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE) as daemon):
            parked_entry_pid = None
            observed_stop = None
            stderr = None
            drained = bytearray()
            try:
                ready = Path(lifecycle_paths.ready_file_path(admission.idle.store,
                             platform=sys.platform, environ=env, home=str(home)))
                if phase != 'pre_ready':
                    self.wait_until(ready.exists)
                    data = json.loads(ready.read_bytes())
                    peer = self.connect(data)
                    self.sign_in(peer, keys=keys)
                    raw = draft(kind='QUESTION', to='operator', needs='answer', subject='Local decision',
                                body='Can we proceed?\n')
                    reply = peer.call('relay.submit', {'draft_base64': base64.b64encode(raw).decode(),
                                                       'submission_key': 'question'})
                    self.assertIn('result', reply)
                def observed_park():
                    return parked.exists() and parked.stat().st_size

                if phase in ('before_final', 'first_read'):
                    what = 'final check' if phase == 'before_final' else 'before first claim'
                    message = ('timed out waiting for the custodian to park at final check'
                               if phase == 'before_final' else
                               'timed out waiting for the custodian to park before first claim')
                    self._wait_with_marker_diagnostic(
                        lambda: self.wait_until(observed_park, message=message), observed_park,
                        what, daemon, '--private-notifier-custodian', drained)
                else:
                    self.wait_until(observed_park)
                if phase == 'pre_ready':
                    # The foreground is still inside Popen while the custodian starts.
                    self.wait_for_host_progress(custodian_ready.exists, 'custodian ready send')
                    custodian = int(parked.read_text())
                    parked_entry_pid = custodian
                    self.assertFalse(ready.exists())
                    with (root / 'api-service.lock').open('rb') as original:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(original, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        self.assertEqual(store_layout._inode(os.fstat(original.fileno())), admission.idle.lock)
                    self.verify_custodian_inventory(custodian, daemon.pid, root, ready.parent)
                self.assertEqual(issued.exists(), phase == 'late_return')
                if phase == 'first_read':
                    self.assertEqual(parked.read_text(), 'before first claim')
                    self.assertFalse(eof.exists())
                    with closing(store_layout.open_catalogue_readonly(root)) as catalogue:
                        pending = catalogue.execute('SELECT * FROM queue_notifications').fetchall()
                        health = catalogue.execute('SELECT * FROM queue_notifier_health').fetchall()
                    self.assertTrue(pending)
                    daemon.kill()
                    _, stderr = daemon.communicate(timeout=5)
                    self.assertEqual(daemon.returncode, -signal.SIGKILL, f'daemon stderr={stderr!r}')
                    release.touch()
                    self.wait_until(eof.exists)
                    self.assertFalse(issued.exists())
                    observed = arm / 'readback'
                    shutil.copytree(root, observed)
                    with closing(store_layout.open_catalogue(observed)) as catalogue:
                        self.assertEqual(catalogue.execute('SELECT * FROM queue_notifications').fetchall(), pending)
                        self.assertEqual(catalogue.execute('SELECT * FROM queue_notifier_health').fetchall(), health)
                    print(json.dumps({'installed_custody': phase, 'build': data['build_id'],
                                      'foreground_status': daemon.returncode, 'first_read_eof': True,
                                      'stop_unavailable_to_custodian': True, 'issued': False,
                                      'receipt_and_health_unchanged': True}))
                    return
                sent = time.monotonic()
                daemon.terminate()
                if early:
                    try:
                        self.wait_for_host_progress(lambda: marker.exists() or daemon.poll() is not None,
                                                    'stop observed after SIGTERM')
                    except AssertionError as error:
                        observed_stop = stop_facts(sent, 'ceiling')
                        self.fail(f'{error}; {json.dumps(observed_stop)}')
                    observed_stop = stop_facts(sent, 'daemon-exit' if not marker.exists() else 'marker')
                    self.assertTrue(observed_stop['marker'], f'missing stop marker; {json.dumps(observed_stop)}')
                    if phase == 'pre_ready':
                        self.assertEqual(json.loads(marker.read_text()), {'admission_closed': True, 'attempt': True})
                    else:
                        atomic_write(release, 'after-marker')
                if phase == 'overlap':
                    self.wait_until(retiring.exists)
                    release.touch()
                    self.wait_until(claimed.exists)
                _, stderr = daemon.communicate(timeout=60)
                elapsed = time.monotonic() - sent
                self.assertEqual(daemon.returncode, 0 if phase == 'pre_ready' else 75, stderr)
                # Main-Mac probe 20261207-221242: 3 s clears the early tail (1.835 s)
                # but still rejects the 4 s late wait on the early path.
                self.assertLess(elapsed, 3 if early else 5, f'daemon stderr={stderr!r}')
                if early:
                    self.assertFalse(issued.exists())
                    saved_exit = read_optional(parked_exit)
                    self.assertIsNotNone(saved_exit, 'missing parked exit record')
                    self.assertEqual(json.loads(saved_exit), {'exit': 'release', 'release_text': 'after-marker'})
                    if phase == 'pre_ready':
                        self.assertTrue(custodian_reaped.exists(), 'foreground did not reap the pre-READY custodian')
                        self.assertEqual(json.loads(custodian_reaped.read_text()), [custodian, 0])
                        with self.assertRaises(ProcessLookupError):
                            os.kill(custodian, 0)
                    if phase == 'before_final':
                        self.assertTrue(eof.exists())
                elif phase == 'overlap':
                    after_exit.touch()
                    self.wait_until(eof.exists)
                    self.assertFalse(issued.exists())
                else:
                    self.assertEqual(issued.exists(), phase == 'late_return')
                    release.touch()
                    self.wait_until(lambda: reaped.exists() and reaped.stat().st_size, seconds=6)
                    pid = int(issued.read_text())
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                print(json.dumps({'installed_custody': phase, 'status': daemon.returncode,
                                  'term_seconds': round(elapsed, 3), 'issued': issued.exists(),
                                  'reaped': reaped.exists(), 'overlap_claim': claimed.exists(),
                                  'eof': eof.exists(), 'stop_unavailable_to_custodian': phase != 'pre_ready',
                                  **({'marker_seconds': observed_stop['elapsed_seconds'],
                                      'parked_exit': json.loads(saved_exit)} if early else {})}))
            finally:
                prior_failure = sys.exception()
                after_exit.touch()
                release.touch()
                if daemon.poll() is None:
                    daemon.kill()
                if stderr is None:
                    _, stderr = daemon.communicate(timeout=60)
                if prior_failure is not None:
                    if drained:
                        stderr = bytes(drained) + stderr
                    prior_failure.add_note(f'daemon stderr={stderr!r}')
                if early:
                    try:
                        cleanup = json.dumps(cleanup_facts(daemon, observed_stop, stderr))
                        print(cleanup)
                        if prior_failure is not None:
                            prior_failure.add_note(f'cleanup evidence: {cleanup}')
                    except (AssertionError, OSError, ValueError) as error:
                        if prior_failure is None:
                            raise
                        prior_failure.add_note(f'unverified cleanup for {phase}: {error}')

    def test_installed_custodian_marker_timeouts_name_the_park_phase(self):
        launcher = self.install_candidate()
        wait_until = self.wait_until
        diagnose = self._wait_with_marker_diagnostic

        def force_timeout(wait, observe, what, daemon, child_arg, drained):
            def expire(_observe, **kwargs):
                return wait_until(lambda: False, seconds=0, **kwargs)

            with (patch.object(self, 'wait_until', side_effect=expire),
                  patch.object(time, 'monotonic', side_effect=itertools.count(0, 31))):
                return diagnose(wait, observe, what, daemon, child_arg, drained)

        for phase, label, position in (('before_final', 'final check', 'at final check'),
                                       ('first_read', 'before first claim', 'before first claim')):
            with self.subTest(phase=phase):
                with (patch.object(self, '_wait_with_marker_diagnostic',
                                   side_effect=force_timeout),
                      self.assertRaises(self.failureException) as failed):
                    self.check_installed_custody_discriminator(launcher, phase)
                lines = traceback.format_exception_only(failed.exception)
                self.assertEqual(lines[0], 'AssertionError: 31 not less than 0 : '
                                 f'timed out waiting for the custodian to park {position}\n')
                self.assertEqual(json.loads(lines[1])['marker_timeout']['what'], label)

    def test_durable_state_timeout_keeps_the_generic_line(self):
        with (patch.object(time, 'monotonic', side_effect=(0, 31)),
              self.assertRaises(self.failureException) as failed):
            self.wait_until(lambda: False, seconds=0)
        self.assertEqual(traceback.format_exception_only(failed.exception),
                         ['AssertionError: 31 not less than 0 : timed out waiting for durable state\n'])

    def test_installed_first_read_eof_after_foreground_loss(self):
        self.check_installed_custody_discriminator(self.install_candidate(), 'first_read')

    @contextmanager
    def start_installed_store(self, launcher, root, directory, admission=None, *,
                              bridge=False, environment=None, pass_fds=(), retirement_fd=None,
                              notifier_source='#!/bin/sh\nexit 0\n'):
        from contextlib import nullcontext

        command = [sys.executable, str(launcher), 'engine', 'serve',
                   '--store-root', str(root), '--seal-root', str(root.with_name(root.name + '-seal'))]
        if bridge:
            program = directory / 'terminal-notifier'
            program.write_text(notifier_source)
            program.chmod(0o700)
            command.extend(('--bridge-port', '0', '--terminal-notifier', str(program)))
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', TMPDIR=str(self.temp))
        env.update(environment or {})
        _absolute_child_environment(env)
        if retirement_fd is not None:
            env['ADT_PRIVATE_RETIREMENT_FD'] = str(retirement_fd)
            pass_fds = (*pass_fds, retirement_fd)
        channels = (nullcontext((None, env)) if admission is None else
                    service_fixture.private_idle(admission, env))
        with channels as (fd, env):
            if fd is not None:
                pass_fds = (*pass_fds, fd)
            proc = subprocess.Popen(command, cwd=directory, env=env, pass_fds=pass_fds,
                                    start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with proc:
            try:
                yield proc
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.communicate(timeout=5)

    def test_child_pythonpath_is_absolute(self):
        runner_directory = os.getcwd()
        launcher = self.base / 'adt'
        with (patch.dict(os.environ, {'PYTHONPATH': '.'}),
              patch.object(subprocess, 'Popen') as popen):
            popen.return_value.poll.return_value = 0
            with self.start_installed_store(launcher, self.base, self.base):
                pass
        entries = popen.call_args.kwargs['env']['PYTHONPATH'].split(os.pathsep)
        self.assertEqual(entries, [runner_directory])
        self.assertTrue(all(os.path.isabs(entry) for entry in entries))

    def test_refusal_fixture_removes_planted_file(self):
        launcher = self.base / 'adt'
        for failing in (False, True):
            with self.subTest(failing=failing):
                directory = self.base / f'refusal-{failing}'
                directory.mkdir()
                planted = directory / 'sitecustomize.py'

                @contextmanager
                def start_child(*args, **kwargs):
                    self.assertTrue(planted.is_file())

                    class Child:
                        returncode = 1

                        def communicate(_child, *, timeout):
                            self.assertTrue(planted.is_file(), 'plant missing during communicate')
                            if failing:
                                raise RuntimeError('synthetic child failure')
                            return b'', b''

                    try:
                        yield Child()
                    finally:
                        self.assertTrue(planted.is_file(), 'plant missing during child cleanup')

                with patch.object(self, 'start_installed_store', start_child):
                    if failing:
                        with self.assertRaisesRegex(RuntimeError, 'synthetic child failure'):
                            self.assert_preopen_refusal(launcher, self.base, directory)
                    else:
                        self.assert_preopen_refusal(launcher, self.base, directory)
                self.assertFalse(planted.exists())

    def ready_from(self, child, *, timeout=TEST_PROGRESS_S):
        self.assertTrue(select.select([child.stdout], [], [], timeout)[0], 'installed ready timed out')
        ready = child.stdout.readline().decode().strip()
        self.assertTrue(ready, child.stderr.read() if not ready else None)
        return Path(ready)

    @staticmethod
    def _communicate_installed(child, marker):
        started = time.monotonic()
        try:
            return child.communicate(timeout=HOST_PROGRESS_CEILING_SECONDS)
        except subprocess.TimeoutExpired as error:
            # Capture the state before start_installed_store kills or drains the child.
            elapsed = time.monotonic() - started
            status = child.poll()
            error.add_note(json.dumps({
                'elapsed_seconds': elapsed,
                'pid': child.pid,
                'state': 'live' if status is None else 'exited',
                'returncode': status,
                'stdout_open': not child.stdout.closed,
                'stderr_open': not child.stderr.closed,
                'stdout_bytes': len(error.stdout or b''),
                'stderr_bytes': len(error.stderr or b''),
                'marker': marker.name,
                'marker_present': marker.exists(),
            }))
            raise

    def assert_preopen_refusal(self, launcher, root, directory, admission=None, *, raw=None):
        marker = directory / 'ordinary-open'
        locator = root / lifecycle_paths._LIVE_LOCATOR
        before = (locator.stat().st_ino, locator.read_bytes()) if locator.exists() else None
        plant_source = f"""
import pathlib, sys
sys.path.insert(0, {str(launcher.parent)!r})
from relay_engine import store_layout
def refused(*args, **kwargs):
    pathlib.Path({str(marker)!r}).touch()
    raise AssertionError('ordinary SQLite opened during rejected launch')
store_layout.sqlite3.connect = refused
"""
        reader = writer = None
        try:
            fds, env = (), {'PYTHONPATH': str(directory)}
            if raw is not None:
                reader, writer = os.pipe()
                os.write(writer, raw)
                os.close(writer)
                writer = None
                fds, env = (reader,), dict(env, ADT_PRIVATE_IDLE_FD=str(reader))
            with (_planted_sitecustomize(directory, plant_source),
                  self.start_installed_store(launcher, root, directory, admission,
                                             environment=env, pass_fds=fds) as child):
                output, diagnostic = self._communicate_installed(child, marker)
                self.assertEqual((child.returncode, output), (1, b''), diagnostic)
            self.assertFalse(marker.exists())
            after = (locator.stat().st_ino, locator.read_bytes()) if locator.exists() else None
            self.assertEqual(after, before)
        finally:
            for fd in (writer, reader):
                if fd is not None:
                    os.close(fd)

    def clean_admitted_round(self, launcher, root, directory, admission, *, bridge=False):
        reader, writer = os.pipe()
        try:
            with self.start_installed_store(launcher, root, directory, admission,
                                            bridge=bridge, retirement_fd=writer) as child:
                os.close(writer)
                writer = None
                ready = self.ready_from(child)
                target = self.live_target(root)
                self.assertIsNotNone(target)
                self.assertEqual(target.ready_path, str(ready))
                observation = json.loads(ready.read_bytes())
                self.assertEqual(observation['store_id'], admission.idle.store)
                live = json.loads((root / lifecycle_paths._LIVE_LOCATOR).read_bytes())
                arm = store_layout.IncumbentGuard._parse_record(store_layout._canonical_frame(live['arm']))
                self.assertNotEqual(arm.owner.epoch, admission.idle.disposition.prior_epoch)
                if bridge:
                    printed = subprocess.check_output([sys.executable, str(launcher), 'console', 'open',
                        '--store-root', str(root), '--print'], timeout=TEST_PROGRESS_S)
                    self.assertTrue(printed.startswith(observation['bridge_origin'].encode()))
                child.terminate()
                output, diagnostic = self._communicate_installed(child, ready)
                self.assertEqual((child.returncode, output), (0, b''), diagnostic)
                self.assertFalse(ready.exists())
            received, reader = reader, None
            idle, proof = api_service._read_idle_receipt(received, deadline=time.monotonic() + 2)
            self.assertEqual(proof.prior_epoch, arm.owner.epoch)
            self.assertEqual(idle.lock, admission.idle.lock)
            print(json.dumps({'installed_restart': 'clean', 'build': observation['build_id'],
                              'bridge': bridge, 'epoch': arm.owner.epoch, 'same_lock': True}))
            return service_fixture.AdmissionFixture(idle, proof)
        finally:
            for fd in (writer, reader):
                if fd is not None:
                    os.close(fd)

    def test_composed_owner_birth_refuses_replaced_parent_before_creation(self):
        from unittest.mock import Mock

        from relay_engine import approval_seal, operator_terminal, owner_start
        from relay_engine.tests.test_owner_start import installed_key

        home = self.home.resolve()
        root = home / '.adt' / 'store'
        root.parent.mkdir(mode=0o700)
        moved = root.parent.with_name('signed-parent')
        owner_directory = home / '.adt-owner' / 'receipts'
        owner_directory.parent.mkdir(mode=0o700)
        owner_directory.mkdir(mode=0o700)
        original_parent = store_layout._inode(root.parent.stat())
        key = self.base / 'ephemeral-signer'
        subprocess.run(['/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)],
                       check=True, capture_output=True, timeout=60)
        pub = installed_key(key.with_suffix('.pub'), None)
        spawn = Mock()
        native_mkdir = os.mkdir
        observations = []
        attempt = None

        def prove(message):
            return subprocess.run(['/usr/bin/ssh-keygen', '-Y', 'sign', '-f', str(key),
                                   '-n', 'adt-terminal-check-v1'], input=message, check=True,
                                  capture_output=True, timeout=60).stdout

        def authorize(selection):
            nonlocal attempt
            attempt = owner_start.authorize_owner_start(
                selection, owner_start.NativeIdentity.current(), prove=prove, show=lambda _: None)
            return attempt

        def mkdir(path, mode=0o777, *, dir_fd=None):
            if path == root.name:
                parent = store_layout._inode(os.fstat(dir_fd))
                observations.append(('mkdir', parent))
            native_mkdir(path, mode, dir_fd=dir_fd)

        class GuardedBirthObserved(Exception):
            pass

        def birth(selection, consume):
            def observe(selected_root, store, project, parent):
                self.assertEqual((selected_root, store, project), (root, selection.store, P))
                observations.append(('consume', parent))
                consume(selected_root, store, project, parent)

            root.parent.rename(moved)
            root.parent.mkdir(mode=0o700)
            replacement = store_layout._inode(root.parent.stat())
            with patch.object(store_layout.sqlite3, 'connect', wraps=store_layout.sqlite3.connect) as sqlite:
                with self.assertRaisesRegex(store_layout.LayoutFault, 'birth-unproved'):
                    owner_start.production_birth(selection, observe)
                sqlite.assert_not_called()
            self.assertEqual(observations, [('consume', replacement)])
            self.assertFalse(attempt._uses.birth)
            self.assertFalse(root.exists())
            self.assertFalse((moved / root.name).exists())
            spawn.assert_not_called()
            root.parent.rmdir()
            moved.rename(root.parent)

            frame = owner_start.production_birth(selection, observe)
            self.assertEqual(observations, [('consume', replacement), ('consume', original_parent),
                                           ('mkdir', original_parent)])
            self.assertTrue(attempt._uses.birth)
            with self.assertRaisesRegex(store_layout.LayoutFault, 'birth-unproved'):
                consume(root, selection.store, P, original_parent)
            idle, proof = store_layout._decode_idle_receipt(frame)
            with store_layout.IncumbentGuard.acquire(root, expected_lock=idle.lock) as guard:
                guard.verify_idle(idle, proof)
                with closing(store_layout._immutable_incumbent_read(store_layout.catalogue_path(root))) as catalogue:
                    self.assertEqual(catalogue.execute(
                        'SELECT kind FROM catalogue_identity WHERE id=1').fetchone(), ('production',))
            print(json.dumps({'replaced_parent': replacement, 'signed_parent': original_parent,
                              'held_create_parent': observations[-1][1], 'store': idle.store,
                              'original_lock': idle.lock, 'replay_refused': True, 'spawn': False}))
            raise GuardedBirthObserved

        with (patch.object(store_layout, 'production_root', return_value=root),
              patch.object(approval_seal, 'production_root',
                           return_value=(self.base / 'composed-birth-seal').resolve()),
              patch.object(operator_terminal, '_installed_key', return_value=pub),
              patch.object(os, 'mkdir', side_effect=mkdir),
              self.assertRaises(GuardedBirthObserved)):
            owner_start.run_owner(root, P, initialize=True, project_name='selected-project', bridge_port=None,
                                  authorize=authorize, launch=spawn, birth_provider=birth, show=lambda _: None)
        spawn.assert_not_called()

    def test_installed_acknowledgement_does_not_block_start_or_serving(self):
        import pty

        from relay_engine import api_client

        package = self.install_candidate().resolve().parents[1]
        home = self.home.resolve()
        drop_in = home / '.agents' / 'skills'
        drop_in.parent.mkdir(mode=0o700)
        package.rename(drop_in)
        launcher = drop_in / 'tools' / 'adt'
        overlay = self.base / 'ack-overlay'
        overlay.mkdir(mode=0o700)
        (home / '.adt-owner' / 'receipts').mkdir(mode=0o700, parents=True)
        (home / '.adt-owner').chmod(0o700)
        planted = overlay / 'sitecustomize.py'
        self.addCleanup(planted.unlink, missing_ok=True)
        planted.write_text(f"""
import hmac, os, pathlib, socket, sys, time
sys.path.insert(0, {str(launcher.parent)!r})
from relay_engine import adt_cli, approval_seal, operator_terminal, owner_start, submit
directory = pathlib.Path({str(overlay)!r})
from relay_engine import account_paths
account_paths.account_home = lambda: {str(home)!r}
seal_root = (pathlib.Path({str(home)!r}) / 'served-seal').resolve()
approval_seal.production_root = lambda: seal_root

def sign(message):
    return hmac.digest(b'ephemeral-installed-fixture', message, 'sha256')

def verify(message, proof):
    if not hmac.compare_digest(sign(message), proof):
        raise operator_terminal.OperatorCheckRefused('bad_signature')

operator_terminal._verify_signature = verify
authorize = owner_start.authorize_owner_start
owner_start.authorize_owner_start = lambda selection, owner, *, prove, show: authorize(
    selection, owner, prove=sign, show=show)

if sys.argv[1:2] == ['--private-notifier-custodian']:
    sendall = socket.socket.sendall
    def hold(self, data, *args):
        if b'"kind":"ready"' in data:
            (directory / 'custodian').write_text(str(os.getpid()))
            deadline = time.monotonic() + 60
            while not (directory / 'release').exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError('test did not release custodian')
                time.sleep(0.01)
        return sendall(self, data, *args)
    socket.socket.sendall = hold
elif sys.argv[1:3] == ['engine', 'serve']:
    original_main = adt_cli.main
    def main(argv, **kwargs):
        custodian = kwargs['queue_notifier'].__globals__['_NotifierCustodian']
        original_ack = custodian.acknowledge
        def record_ack(self, *args):
            (directory / 'ack-entered').touch()
            result = (original_ack(self, time.monotonic() + 30, args[1])
                      if args else original_ack(self))
            (directory / 'ack-exited').write_text(str(result))
            return result
        custodian.acknowledge = record_ack
        return original_main(argv, **kwargs)
    adt_cli.main = main
""")
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=str(overlay), HOME=str(home))
        command = [sys.executable, str(launcher), 'engine', 'run', '--store-root', str(home / '.adt' / 'store'),
                   '--project-id', P, '--bridge-port', '0', '--initialize', '--project-name', 'selected-project']
        terminal_pid, terminal = pty.fork()
        if terminal_pid == 0:
            try:
                os.execve(sys.executable, command, env)
            finally:
                os._exit(127)
        status = None
        transcript = bytearray()

        def reap_terminal():
            nonlocal status
            seen, result = os.waitpid(terminal_pid, os.WNOHANG)
            if seen:
                status = result
            return bool(seen)

        try:
            deadline = time.monotonic() + TEST_PROGRESS_S
            while b'/ready.json' not in transcript and time.monotonic() < deadline:
                if select.select([terminal], [], [], 0.1)[0]:
                    try:
                        chunk = os.read(terminal, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    transcript.extend(chunk)
            output = transcript.decode(errors='replace')
            ready = [line for line in output.splitlines() if line.startswith('/') and line.endswith('/ready.json')]
            self.assertEqual(len(ready), 1, output)
            self.wait_until((overlay / 'ack-entered').exists)
            self.wait_until(lambda: (overlay / 'custodian').exists() and (overlay / 'custodian').stat().st_size)
            self.assertFalse((overlay / 'ack-exited').exists())
            # Opening the client completes protocol.connect over the real Unix socket.
            client = api_client.ApiClient.open(api_client.read_ready_file(ready[0]), deadline=time.monotonic() + 2)
            client.close()
            self.assertFalse((overlay / 'ack-exited').exists())
            (overlay / 'release').touch()
            self.wait_until(lambda: (overlay / 'ack-exited').exists() and (overlay / 'ack-exited').stat().st_size)
            self.assertEqual((overlay / 'ack-exited').read_text(), 'True')
            os.write(terminal, b'\x03')
            self.wait_until(reap_terminal)
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
            with self.assertRaises(ProcessLookupError):
                os.kill(int((overlay / 'custodian').read_text()), 0)
        finally:
            (overlay / 'release').touch()
            os.close(terminal)
            if status is None and not reap_terminal():
                os.kill(terminal_pid, signal.SIGTERM)
                try:
                    self.wait_until(reap_terminal)
                except AssertionError:
                    os.kill(terminal_pid, signal.SIGKILL)
                    os.waitpid(terminal_pid, 0)

    def test_installed_foreground_owner_clean_restart(self):
        import hashlib
        import pty
        import sqlite3

        from relay_engine import owner_start, version

        package = self.install_candidate().resolve().parents[1]
        scratch = self.base.resolve()
        home = self.home.resolve()
        drop_in = home / '.agents' / 'skills'
        drop_in.parent.mkdir(mode=0o700)
        package.rename(drop_in)
        launcher = drop_in / 'tools' / 'adt'
        installed = launcher.parent
        root = home / '.adt' / 'store'
        overlay = scratch / 'synthetic'
        overlay.mkdir(mode=0o700)
        trace = scratch / 'installed.jsonl'
        marker = scratch / 'ordinary-open'
        exits = scratch / 'custodian-exits.jsonl'
        planted = overlay / 'sitecustomize.py'
        self.addCleanup(planted.unlink, missing_ok=True)
        planted.write_text(f"""
import atexit, hashlib, hmac, json, os, pathlib, sqlite3, sys, time
sys.path.insert(0, {str(installed)!r})
from relay_engine import adt_cli, api_service, approval_seal, operator_terminal, owner_start, store_layout, submit
base = pathlib.Path(os.environ['ADT_SYNTHETIC_HOME'])
assert base.is_relative_to(pathlib.Path({str(scratch)!r}))
from relay_engine import account_paths
os.environ['HOME'] = str(base)
account_paths.account_home = lambda: str(base)
seal_root = (base / 'served-seal').resolve()
approval_seal.production_root = lambda: seal_root
trace = pathlib.Path({str(trace)!r})
exits = pathlib.Path({str(exits)!r})
round_tag = os.environ['ADT_SYNTHETIC_ROUND']
custodian = '--private-notifier-custodian' in sys.orig_argv

if custodian:
    @atexit.register
    def custodian_exit():
        with exits.open('a') as out:
            print(json.dumps({{'pid': os.getpid(), 'round': round_tag, 't': time.monotonic()}}), file=out)

def emit(data):
    with trace.open('a') as out:
        print(json.dumps(data), file=out)

emit({{'pid': os.getpid(), 'round': round_tag, 'custodian': custodian,
       'origins': [module.__file__ for module in
       (adt_cli, api_service, owner_start, store_layout)], 'sqlite': sqlite3.sqlite_version,
       'interpreter': sys.executable}})

def sign(message):
    return hmac.digest(b'ephemeral-installed-fixture', message, 'sha256')

def verify(message, proof):
    if not hmac.compare_digest(sign(message), proof):
        raise operator_terminal.OperatorCheckRefused('bad_signature')

operator_terminal._verify_signature = verify
authorize = owner_start.authorize_owner_start

def confirm(selection, owner, *, prove, show):
    return authorize(selection, owner, prove=sign, show=show)

owner_start.authorize_owner_start = confirm
collect = owner_start._collect_retirement

def returned(child, retirement, stop):
    frame = collect(child, retirement, stop)
    emit({{'reaped_pid': child.pid, 'native_exit': child.returncode,
           'receipt_sha256': hashlib.sha256(frame).hexdigest()}})
    return frame

owner_start._collect_retirement = returned
if os.environ.get('ADT_SYNTHETIC_REFUSAL'):
    def forbidden(*args, **kwargs):
        pathlib.Path({str(marker)!r}).touch()
        raise AssertionError('SQLite opened during rejected admission')
    sqlite3.connect = forbidden
""")
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=str(overlay),
                   HOME=str(home), ADT_SYNTHETIC_HOME=str(home))

        def trace_rows(path=trace):
            if not path.exists():
                return []
            return [json.loads(line) for line in path.read_text().splitlines()]

        def fixture_custodians(rows):
            return [row for row in rows if row.get('custodian') is True]

        def gone(pid):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            return False

        def fixture_pid(pid):
            result = subprocess.run(['ps', '-ww', '-p', str(pid), '-o', 'command='],
                                    capture_output=True, text=True, timeout=60)
            return (result.returncode == 0 and str(launcher) in result.stdout
                    and '--private-notifier-custodian' in result.stdout)

        def clean_custodians():
            # Read the startup trace even if a refusal assertion failed early.
            pids = {row['pid'] for row in fixture_custodians(trace_rows())}
            active = {pid for pid in pids if not gone(pid) and fixture_pid(pid)}
            forced = sorted(active)
            for event, limit in ((signal.SIGTERM, 3), (signal.SIGKILL, 2)):
                for pid in active:
                    if fixture_pid(pid):
                        try:
                            os.kill(pid, event)
                        except ProcessLookupError:
                            pass
                deadline = time.monotonic() + limit
                while active and time.monotonic() < deadline:
                    active = {pid for pid in active if not gone(pid)}
                    if active:
                        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
            self.assertFalse(active, ('fixture custodian cleanup incomplete', sorted(active)))
            if forced:
                print(json.dumps({'custodian_cleanup': 'gone', 'fixture_pids': forced}), flush=True)

        self.addCleanup(clean_custodians)

        def receipt_directory(directory):
            receipts = directory / '.adt-owner' / 'receipts'
            receipts.mkdir(mode=0o700, parents=True)
            receipts.parent.chmod(0o700)
            return receipts

        receipts = receipt_directory(home)

        def command(selected_root, *, initialize=False, project=P):
            argv = [sys.executable, str(launcher), 'engine', 'run', '--store-root', str(selected_root),
                    '--project-id', project, '--bridge-port', '0']
            if initialize:
                argv += ['--initialize', '--project-name', 'selected-project']
            return argv

        def arm():
            return store_layout.IncumbentGuard._parse_record((root / store_layout._INCUMBENT).read_bytes())

        def retained(expected):
            receipt, = receipts.iterdir()
            frame = receipt.read_bytes()
            idle, proof = store_layout._decode_idle_receipt(frame)
            self.assertEqual((idle.root, idle.lock, idle.store, idle.project, proof.prior_epoch),
                             (expected.root, expected.lock, expected.store, expected.project, expected.owner.epoch))
            with store_layout.IncumbentGuard.acquire(root, expected_lock=expected.lock) as guard:
                guard.verify_idle(idle, proof)
            expected_return = {'reaped_pid': expected.owner.pid, 'native_exit': 0,
                               'receipt_sha256': hashlib.sha256(frame).hexdigest()}
            self.assertIn(expected_return, [json.loads(line) for line in trace.read_text().splitlines()])
            return {**expected_return, 'raw_receipt_base64': base64.b64encode(frame).decode('ascii')}

        refusals = 0

        def refuse(argv, expected, *, selected_home=home, environment=env, pass_fds=()):
            nonlocal refusals
            refusals += 1
            tag = f'refuse-{refusals}'
            before = len(trace_rows())
            result = subprocess.run(argv, env=dict(environment, ADT_SYNTHETIC_HOME=str(selected_home),
                                                   ADT_SYNTHETIC_REFUSAL='1', ADT_SYNTHETIC_ROUND=tag),
                                    pass_fds=pass_fds, capture_output=True, timeout=60)
            self.assertEqual((result.returncode, result.stdout), (1, b''), result.stderr)
            self.assertIn(expected, result.stderr)
            self.assertFalse(marker.exists())
            new = trace_rows()[before:]
            refused = [row for row in new if row.get('custodian') is False and row.get('round') == tag]
            self.assertEqual(len(refused), 1, ('expected one refusal startup', new))
            self.assertEqual(len(new), 1, ('unexpected refusal-window row', new))

        self.assertFalse(root.exists())
        terminal_pid, terminal = pty.fork()
        if terminal_pid == 0:
            try:
                os.execve(sys.executable, command(root, initialize=True),
                          dict(env, ADT_SYNTHETIC_ROUND='initial'))
            finally:
                os._exit(127)
        status = None
        transcript = bytearray()

        def reap_terminal():
            nonlocal status
            seen, exit_status = os.waitpid(terminal_pid, os.WNOHANG)
            if seen:
                status = exit_status
                return True
            return False

        try:
            deadline = time.monotonic() + TEST_PROGRESS_S
            while b'/ready.json' not in transcript and time.monotonic() < deadline:
                if select.select([terminal], [], [], 0.1)[0]:
                    try:
                        data = os.read(terminal, 4096)
                    except OSError:
                        break
                    if not data:
                        break
                    transcript.extend(data)
            ready_lines = [line for line in transcript.decode(errors='replace').splitlines()
                           if line.endswith('/ready.json') and line.startswith('/')]
            self.assertEqual(len(ready_lines), 1, transcript.decode(errors='replace'))
            ready = Path(ready_lines[0])
            metadata = json.loads(ready.read_bytes())
            expected_build = version.fingerprint(Path(__file__).resolve().parents[2])
            self.assertEqual(metadata['build_id'], expected_build)
            self.assertEqual(version.fingerprint(installed), expected_build)
            live = arm()
            self.assertEqual((live.store, live.project), (metadata['store_id'], P))
            self.assertEqual(os.getpgid(terminal_pid), terminal_pid)
            self.assertEqual(os.getpgid(live.owner.pid), live.owner.pid)
            with closing(store_layout.open_catalogue_readonly(root)) as catalogue:
                self.assertEqual(catalogue.execute(
                    'SELECT store_id, kind FROM catalogue_identity WHERE id=1').fetchone(),
                                 (live.store, 'production'))
            installed_launch = subprocess.check_output(
                [sys.executable, str(launcher), 'console', 'open', '--store-root', str(root), '--print'],
                env=dict(env, ADT_SYNTHETIC_ROUND='console'), timeout=TEST_PROGRESS_S).decode().strip()
            self.assertEqual(urlsplit(installed_launch).netloc, urlsplit(metadata['bridge_origin']).netloc)
            os.write(terminal, b'\x03')
            self.wait_until(reap_terminal)
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
            self.assertFalse(ready.exists())
            first_return = retained(live)
        finally:
            os.close(terminal)
            if status is None:
                os.kill(terminal_pid, signal.SIGTERM)
                try:
                    self.wait_until(reap_terminal)
                except AssertionError:
                    os.kill(terminal_pid, signal.SIGKILL)
                    os.waitpid(terminal_pid, 0)

        infrastructure = scratch / 'infrastructure'
        infrastructure.mkdir(mode=0o700)
        receipt_directory(infrastructure)
        partial_root = infrastructure / '.adt' / 'store'
        partial_root.parent.mkdir(mode=0o700)
        partial_root.mkdir(mode=0o700)
        infrastructure_file = partial_root / store_layout._INCUMBENT_LOCK
        infrastructure_file.touch(mode=0o600)
        original_infrastructure = (infrastructure_file.stat().st_ino, infrastructure_file.read_bytes())
        refuse(command(partial_root, initialize=True), b'startup_selection', selected_home=infrastructure)
        self.assertEqual(list(partial_root.iterdir()), [infrastructure_file])
        self.assertEqual((infrastructure_file.stat().st_ino, infrastructure_file.read_bytes()),
                         original_infrastructure)
        first_frame = base64.b64decode(first_return['raw_receipt_base64'])
        idle, proof = store_layout._decode_idle_receipt(first_frame)
        with service_fixture.private_idle(service_fixture.AdmissionFixture(idle, proof), env) as (fd, child_env):
            refuse([sys.executable, str(launcher), 'engine', 'serve', '--store-root', str(root),
                    '--bridge-port', '0'], b'startup-unverified',
                   environment=child_env, pass_fds=(fd,))
        self.assertEqual((root / store_layout._INCUMBENT).read_bytes(), store_layout._canonical_frame(asdict(idle)))
        changed_project = str(uuid4())
        wrong_receipt = receipts / owner_start._receipt_name(root, changed_project)
        wrong_receipt.write_bytes(first_frame)
        wrong_receipt.chmod(0o600)
        try:
            refuse(command(root, project=changed_project), b'receipt-unproved')
            self.assertEqual(wrong_receipt.read_bytes(), first_frame)
        finally:
            wrong_receipt.unlink()

        def stop_round(round_tag, *, kill_child=False):
            with subprocess.Popen(command(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env=dict(env, ADT_SYNTHETIC_ROUND=round_tag)) as owner:
                try:
                    next_ready = self.ready_from(owner, timeout=TEST_PROGRESS_S)
                    current = arm()
                    self.assertNotEqual(current.owner.epoch, live.owner.epoch)
                    self.assertEqual(current.lock, live.lock)
                    if kill_child:
                        os.kill(current.owner.pid, signal.SIGKILL)
                    else:
                        owner.terminate()
                    output, error = owner.communicate(timeout=60)
                    self.assertEqual((owner.returncode == 0, output), (not kill_child, b''), error)
                    if kill_child:
                        self.assertEqual(arm(), current)
                    else:
                        self.assertFalse(next_ready.exists())
                    return current
                finally:
                    if owner.poll() is None:
                        owner.terminate()
                        try:
                            owner.communicate(timeout=60)
                        except subprocess.TimeoutExpired:
                            owner.kill()
                            owner.communicate(timeout=3)

        successor = stop_round('successor')
        second_return = retained(successor)
        abandoned = stop_round('abandoned', kill_child=True)
        receipt, = receipts.iterdir()
        self.assertEqual(receipt.read_bytes(), base64.b64decode(second_return['raw_receipt_base64']))
        recovered = stop_round('recovered')
        restarted_at = time.monotonic()
        self.assertNotEqual(recovered.owner.epoch, abandoned.owner.epoch)
        self.assertEqual(recovered.owner.notifier, 'builtin' if notifier_eligible_on_host() else 'off')
        retained(recovered)
        rows = fixture_custodians(trace_rows())
        qualified = notifier_eligible_on_host()
        self.assertEqual(sorted(row['round'] for row in rows),
                         ['abandoned', 'initial', 'recovered', 'successor'] if qualified else [],
                         ('custodian startups per eligible round', rows))
        pid_rounds = {row['pid']: row['round'] for row in rows}
        self.assertEqual(len(pid_rounds), len(rows), rows)
        exit_by = restarted_at + 5
        deadline = restarted_at + 60
        while pid_rounds:
            exiting = [row for row in trace_rows(exits) if row['t'] <= exit_by]
            exited = {(row['pid'], row['round']) for row in exiting}
            pending = [(pid, tag) for pid, tag in pid_rounds.items()
                       if (pid, tag) not in exited or not gone(pid)]
            left = deadline - time.monotonic()
            self.assertGreaterEqual(left, 0, ('missing custodian exit or disappearance', pending, exited))
            if not pending:
                print(json.dumps({'custodian_exit_witness': exiting, 'deadline': exit_by, 'observe_by': deadline}), flush=True)
                break
            time.sleep(min(left, 0.05))
        self.assertEqual(arm().phase, 'idle')
        events = [json.loads(line) for line in trace.read_text().splitlines()]
        origins = sorted({origin for entry in events for origin in entry.get('origins', ())})
        self.assertEqual(origins, [str(installed / 'relay_engine' / name) for name in
                                   ('adt_cli.py', 'api_service.py', 'owner_start.py', 'store_layout.py')])
        interpreters = {os.path.realpath(entry['interpreter']) for entry in events if 'interpreter' in entry}
        self.assertEqual(interpreters, {os.path.realpath(sys.executable)})
        self.assertEqual({entry['sqlite'] for entry in events if 'sqlite' in entry}, {sqlite3.sqlite_version})
        print(json.dumps({'platform': sys.platform, 'machine': os.uname().machine,
                          'uid': os.geteuid(), 'python': sys.version, 'sqlite': sqlite3.sqlite_version,
                          'installed_origins': origins, 'build': metadata['build_id'],
                          'terminal_ctrl_c': True, 'terminal_exit': os.waitstatus_to_exitcode(status),
                          'first': {**first_return, 'epoch': live.owner.epoch},
                          'restart': {**second_return, 'epoch': successor.owner.epoch},
                          'store': live.store, 'project': live.project, 'same_lock': successor.lock,
                          'refusals_before_sqlite': ['infrastructure', 'missing-proof', 'changed-selection'],
                          'recovered_epoch': recovered.owner.epoch}))

    def test_installed_disposable_guarded_restart(self):
        launcher = self.install_candidate()
        directory = self.base / 'clean'
        directory.mkdir(mode=0o700)
        root = directory / 'store'
        admission = service_fixture.admitted_store_fixture(
            root, P, project_name='service', seal_root=root.with_name(root.name + '-seal'))
        retired = self.clean_admitted_round(launcher, root, directory, admission, bridge=True)
        self.assert_preopen_refusal(launcher, root, directory, admission)
        self.assert_preopen_refusal(launcher, root, directory, raw=b'{}')
        self.clean_admitted_round(launcher, root, directory, retired)
        legacy = self.base / 'legacy'
        legacy.mkdir(mode=0o700)
        legacy_root = legacy / 'store'
        with closing(store_layout.open_catalogue(legacy_root, kind='isolated')) as catalogue, catalogue:
            store_id = store_layout._row(catalogue, 'SELECT store_id FROM catalogue_identity')[0]
            store_layout.reserve_project(catalogue, P, 'legacy', 1)
            store_layout.activate_project(catalogue, P)
        with closing(store_layout.open_ledger(legacy_root, P, create=True)) as ledger, ledger:
            ledger.execute('INSERT INTO projects(id,name,created_at) VALUES (?, ?, ?)',
                           (P, 'legacy', 1)).close()
        for path in (store_layout.catalogue_path(legacy_root), store_layout.ledger_path(legacy_root, P)):
            path.chmod(0o600)
        (legacy_root / 'api-service.lock').touch(mode=0o600)
        self.assert_preopen_refusal(launcher, legacy_root, legacy)
        with store_layout.IncumbentGuard.acquire(legacy_root) as guard:
            proof = guard._offline_checkpoint(store_id, P, b'disposable runner owns pre-service offline fixture')
            idle, retained = guard.enroll_existing(proof)
        self.clean_admitted_round(launcher, legacy_root, legacy,
                                  service_fixture.AdmissionFixture(idle, retained))
        self.check_installed_recovery(launcher, 'recover')
        for mode in ('reader', 'sidecar', 'reentry', 'notifier'):
            with self.subTest(mode=mode):
                self.check_installed_recovery(launcher, mode)

    def test_installed_stop_with_unproved_admission_keeps_armed(self):
        launcher = self.install_candidate()
        for cut in ('during_identity', 'immediately_after_arm'):
            with self.subTest(cut=cut):
                self.check_unproved_admission_stop(launcher, cut)
        directory = self.base / 'verified-stop'
        directory.mkdir(mode=0o700)
        root = directory / 'store'
        admission = service_fixture.admitted_store_fixture(
            root, P, project_name='verified', seal_root=root.with_name(root.name + '-seal'))
        self.clean_admitted_round(launcher, root, directory, admission)

    def check_unproved_admission_stop(self, launcher, cut):
        directory = self.base / cut
        directory.mkdir(mode=0o700)
        root = directory / 'store'
        admission = service_fixture.admitted_store_fixture(root, P, project_name='admitted')
        other = directory / 'other'
        wrong = service_fixture.admitted_store_fixture(other, P, project_name='different Store')
        self.assertNotEqual(wrong.idle.store, admission.idle.store)
        store_layout.catalogue_path(other).replace(store_layout.catalogue_path(root))
        record = root / store_layout._INCUMBENT
        parked = directory / 'parked'
        started = directory / 'startup-result'
        protected = directory / 'protected'
        writable = directory / 'ordinary-writable'
        plant_source = f"""
import json, pathlib, sys, time
sys.path.insert(0, {str(launcher.parent)!r})
from relay_engine import api_service, store_layout

original_start = api_service.ApiService.start
original_arm = store_layout.IncumbentGuard.arm
original_protected_read = store_layout.IncumbentGuard._protected_read
original_connect = store_layout.sqlite3.connect
service = None
immutable_reads = 0
park_on_catalogue_open = False

def wait_for_stop():
    marker = pathlib.Path({str(parked)!r})
    staging = marker.with_suffix('.tmp')
    staging.write_bytes(pathlib.Path({str(record)!r}).read_bytes())
    staging.replace(marker)
    deadline = time.monotonic() + 60
    while not service.is_stopping():
        if time.monotonic() >= deadline:
            raise AssertionError('foreground STOP did not arrive')
        time.sleep(0.01)

def start(self):
    global service
    service = self
    result = original_start(self)
    pathlib.Path({str(started)!r}).write_text(json.dumps([result, self._admission_unresolved]))
    return result

def arm(guard, idle, owner):
    result = original_arm(guard, idle, owner)
    if {cut!r} == 'immediately_after_arm':
        wait_for_stop()
    return result

def connect(path, *args, **kwargs):
    global immutable_reads, park_on_catalogue_open
    if isinstance(path, str) and path.endswith('?mode=ro&immutable=1'):
        conn = original_connect(path, *args, **kwargs)
        immutable_reads += 1
        if park_on_catalogue_open:
            park_on_catalogue_open = False
            wait_for_stop()
        return conn
    if path != ':memory:':
        pathlib.Path({str(writable)!r}).touch()
        raise AssertionError('unexpected ordinary SQLite setup')
    return original_connect(path, *args, **kwargs)

def protected_read(guard, *args, **kwargs):
    global park_on_catalogue_open
    park_on_catalogue_open = {cut!r} == 'during_identity'
    try:
        return original_protected_read(guard, *args, **kwargs)
    except store_layout.LayoutFault as error:
        pathlib.Path({str(protected)!r}).write_text(json.dumps([error.cause, immutable_reads]))
        raise
    finally:
        park_on_catalogue_open = False

api_service.ApiService.start = start
store_layout.IncumbentGuard.arm = arm
store_layout.IncumbentGuard._protected_read = protected_read
store_layout.sqlite3.connect = connect
"""
        reader, writer = os.pipe()
        try:
            with (_planted_sitecustomize(directory, plant_source),
                  self.start_installed_store(launcher, root, directory, admission, retirement_fd=writer,
                                             environment={'PYTHONPATH': str(directory)}) as child):
                os.close(writer)
                writer = None
                self.wait_until(parked.exists)
                frame = parked.read_bytes()
                arm = store_layout.IncumbentGuard._parse_record(frame)
                self.assertIsNotNone(arm.owner)
                self.assertEqual((arm.phase, arm.store, arm.owner.pid), ('armed', admission.idle.store, child.pid))
                self.assertEqual(arm.lock, admission.idle.lock)
                with self.assertRaisesRegex(store_layout.LayoutFault, 'store-locked'):
                    store_layout.IncumbentGuard.acquire(root, expected_lock=arm.lock)
                since = time.monotonic()
                child.terminate()
                output, diagnostic = child.communicate(timeout=5)
                elapsed = time.monotonic() - since
            self.assertEqual(output, b'')
            self.assertEqual(json.loads(started.read_text()), [None, cut == 'during_identity'])
            cause, immutable_reads = json.loads(protected.read_text())
            self.assertEqual(cause, 'member-unproved')
            self.assertEqual(immutable_reads, 3, 'expected the kind preflight and two protected opens')
            self.assertFalse(writable.exists())
            self.assertFalse((Path(arm.owner.runtime) / 'ready.json').exists())
            self.assertFalse((root / lifecycle_paths._LIVE_LOCATOR).exists())
            self.assertTrue(select.select([reader], [], [], TEST_PROGRESS_S)[0])
            self.assertEqual(os.read(reader, 1), b'')
            with store_layout.IncumbentGuard.acquire(root, expected_lock=arm.lock) as guard:
                self.assertEqual(guard.read(), arm)
                self.assertEqual(record.read_bytes(), frame)
            self.assertEqual(child.returncode, 75, diagnostic)
            self.assertGreaterEqual(elapsed, 3.8, f'daemon stderr={diagnostic!r}')
            self.assertLess(elapsed, 5, f'daemon stderr={diagnostic!r}')
            print(json.dumps({'installed_stop': cut, 'status': child.returncode, 'seconds': round(elapsed, 3),
                              'protected_reads': immutable_reads, 'writable_opens': 0, 'same_inode_return': True,
                              'unchanged_arm': True, 'idle_receipt': False, 'ready_or_locator': False}))
        finally:
            for fd in (writer, reader):
                if fd is not None:
                    os.close(fd)

    def test_installed_recovery_refuses_missing_checkpoint_or_unresolved_publication(self):
        launcher = self.install_candidate()
        for mode in ('missing', 'mismatched', 'publication'):
            with self.subTest(mode=mode):
                self.check_installed_recovery(launcher, mode)

    def test_planted_capture_follows_settle_entry(self):
        self.check_installed_recovery(self.install_candidate(), 'recover', force_order=True)

    def check_installed_recovery(self, launcher, mode, *, force_order=False):
        from inspect import getsource

        directory = self.base / mode
        directory.mkdir(mode=0o700)
        root = directory / 'store'
        trigger = directory / 'checkpoint'
        failed = directory / 'checkpoint-refused'
        issued = directory / 'notifier-issued'
        notifier_source = f"""#!{sys.executable}
import os, pathlib, time
path = pathlib.Path({str(issued)!r})
path.with_suffix('.tmp').write_text(str(os.getpid()))
path.with_suffix('.tmp').replace(path)
time.sleep(600)
"""
        operation_key = 'disposable-original-operation'
        operation_draft = draft(to='operator')

        def seed(path):
            if mode != 'notifier':
                return
            with closing(store_layout.open_catalogue(path)) as catalogue, catalogue:
                catalogue.execute(
                    "INSERT INTO queue_items (item_id,kind,subkind,project_id,raiser,revision,state,"
                    "texts,pins,condition_key,raised_position,raised_at_ms,popup_text) VALUES "
                    "('pending','notice','project_stopped',?,'fixture',1,'pending','{}','{}',"
                    "'fixture',1,1000,'disposable notification')", (P,)).close()
                catalogue.execute("INSERT INTO queue_notifications (item_id,revision,state,next_attempt_at_ms) "
                                  "VALUES ('pending',1,'pending',0)").close()
                catalogue.execute('INSERT INTO queue_notifier_health VALUES (1,2,7)').close()

        admission = service_fixture.admitted_store_fixture(
            root, P, project_name='service', seed=seed, seal_root=root.with_name(root.name + '-seal'))
        reader, writer = os.pipe()
        plant_source = f"""
import json, os, pathlib, sys, threading, time
from dataclasses import asdict
sys.path.insert(0, {str(launcher.parent)!r})
from relay_engine import api_service, api_writer, store_layout, submit
from relay_engine.api_submit import ServiceContext

mode = {mode!r}
key, data = {operation_key!r}, {operation_draft!r}
trigger = pathlib.Path({str(trigger)!r})
failed = pathlib.Path({str(failed)!r})
out = int(os.environ.pop('ADT_FIXTURE_CHECKPOINT_FD'))
os.set_inheritable(out, False)

{getsource(_CheckpointSettleEntry)}
entry = _CheckpointSettleEntry({P!r}, {force_order!r})
{getsource(_submit_checkpoint_fixture_operation)}
def witnessed(self):
    project = {P!r}
    port = self.writer
    join_deadline = time.monotonic() + 60
    outcome = self._join_tickets[project].wait(join_deadline)
    if outcome.state != 'served':
        raise AssertionError(f'checkpoint fixture join: {{outcome.state}} ({{outcome.cause}})')
    ctx = ServiceContext(port, self.clock, self.store_root)
    class Operation:
        files = frozenset({{port.ledger_file(project)}})

        def run(self, connection):
            operator = submit.SeatRef('operator', 'operator', 'operator', None, project)
            return submit.submit(connection, ctx.submit_context(connection, project, operator, key), data)

    until = time.monotonic() + 60
    while not trigger.exists() and time.monotonic() < until:
        time.sleep(0.01)
    try:
        if not trigger.exists():
            raise AssertionError('no runner checkpoint authorization')
        result = _submit_checkpoint_fixture_operation(
            self, join_deadline, lambda: port.submit_callee(project, Operation()))
        if {force_order!r}:
            entry.force_checkpoint_order(port, join_deadline)
        entry.wait_before_capture(join_deadline)
        if mode == 'reader':
            parked = threading.Event()
            def blocked(*args):
                parked.set()
                threading.Event().wait()
            store_layout.open_ledger_readonly = blocked
            threading.Thread(target=port.read, args=(project, lambda conn: None), daemon=True).start()
            if not parked.wait(60):
                raise AssertionError('reader did not reserve before settlement')
        if mode in ('sidecar', 'reentry'):
            settle = port.settle_private_io
            def inject(deadline, *, checkpoint=False):
                settled = settle(deadline, checkpoint=checkpoint)
                if mode == 'sidecar':
                    pathlib.Path(str(store_layout.ledger_path(self.store_root, project)) + '-wal').touch()
                else:
                    try:
                        port.read(project, lambda conn: None)
                    except api_writer.WriterUnavailable:
                        pass
                return settled
            port.settle_private_io = inject
        operation = store_layout._IncumbentOperation(key, data, result)
        checkpoint, snapshot = self._capture_recovery_checkpoint(self._owned_arm, operation)
        payload = {{'arm': asdict(checkpoint.armed), 'members': checkpoint.members,
                    'key': checkpoint.operation.key, 'draft': checkpoint.operation.draft.hex(),
                    'admitted': asdict(checkpoint.operation.admitted), 'snapshot': snapshot}}
        api_service._write_private_frame(out, store_layout._canonical_frame(payload), time.monotonic() + 2)
    except store_layout.LayoutFault as error:
        failed.write_text(error.cause)
        os.close(out)
    threading.Event().wait()

api_service.ApiService.serve_forever = witnessed
"""
        plant = ExitStack()
        try:
            plant.enter_context(_planted_sitecustomize(directory, plant_source))
            environment = {'PYTHONPATH': str(directory), 'ADT_FIXTURE_CHECKPOINT_FD': str(writer)}
            with self.start_installed_store(launcher, root, directory, admission,
                                            environment=environment, pass_fds=(writer,),
                                            bridge=mode == 'notifier', notifier_source=notifier_source) as proc:
                os.close(writer)
                writer = None
                ready = self.ready_from(proc)
                metadata = json.loads(ready.read_bytes())
                raw_live = json.loads((root / lifecycle_paths._LIVE_LOCATOR).read_bytes())
                arm = store_layout.IncumbentGuard._parse_record(store_layout._canonical_frame(raw_live['arm']))

                class DirectChild:
                    pid = proc.pid

                    @property
                    def exitcode(self):
                        return proc.returncode

                    def is_alive(self):
                        return proc.poll() is None

                birth, boot = lifecycle_paths._native_identity(proc.pid)
                child = store_layout._IncumbentChild.observe(DirectChild(), arm, birth, boot)
                self.assertEqual(arm.owner.notifier, 'supplied' if mode == 'notifier' else 'off')
                notifier_pid = None
                if mode == 'notifier':
                    self.wait_until(issued.exists)
                    notifier_pid = int(issued.read_text())
                    os.kill(notifier_pid, 0)
                trigger.touch()
                self.assertTrue(select.select([reader], [], [], TEST_PROGRESS_S)[0], 'no checkpoint disposition')
                received, reader = reader, None
                with os.fdopen(received, 'rb') as stream:
                    payload = stream.read(65537)
                self.assertLessEqual(len(payload), 65536)
                if force_order and not payload:
                    self.assertTrue(failed.exists(), 'recover stopped without a checkpoint refusal')
                    self.assertEqual(failed.read_text(), 'operation-unproved')
                    diagnostics = (root / 'serve-diagnostics.log').read_text().splitlines()
                    self.assertIn('relay_engine.api_service.CheckoutReadRefused',
                                  [json.loads(line).get('exception') for line in diagnostics])
                    self.fail('recover: zero bytes, operation-unproved, CheckoutReadRefused')
                self.assertEqual(proc.poll(), None)
                with self.assertRaisesRegex(store_layout.LayoutFault, 'store-locked'):
                    store_layout.IncumbentGuard.acquire(root, expected_lock=admission.idle.lock)
                if mode in ('reader', 'sidecar', 'reentry', 'notifier'):
                    self.assertFalse(payload)
                    self.assertTrue(failed.read_text() in ('operation-unproved', 'journal-unresolved'))
                    checkpoint = snapshot = None
                else:
                    self.assertTrue(payload)
                    value = json.loads(payload)
                    self.assertEqual(store_layout._canonical_frame(value), payload)
                    self.assertEqual(value['arm'], raw_live['arm'])
                    self.assertEqual(value['key'], operation_key)
                    self.assertEqual(bytes.fromhex(value['draft']), operation_draft)
                    checkpoint = store_layout._IncumbentCheckpoint(
                        arm, tuple(tuple(item) for item in value['members']),
                        store_layout._IncumbentOperation(value['key'], bytes.fromhex(value['draft']),
                                                         submit.Admitted(**value['admitted'])))
                    snapshot = value['snapshot']
                proc.kill()
                proc.communicate(timeout=5)
                self.assertEqual(child.process.exitcode, -signal.SIGKILL)
            if notifier_pid is not None:
                def helper_reaped():
                    try:
                        os.kill(notifier_pid, 0)
                    except ProcessLookupError:
                        return True
                    return False

                self.wait_until(helper_reaped, seconds=6)
            plant.close()
            with store_layout.IncumbentGuard.acquire(root, expected_lock=arm.lock) as guard:
                self.assertEqual(guard.read(), arm)
                if mode == 'recover':
                    publication = api_service._verify_recovery_publications(guard, arm, snapshot)
                    idle, proof = guard.recover(arm, child, checkpoint, publication=publication)
                    self.assertEqual(idle.phase, 'idle')
                    self.assertEqual(proof.prior_epoch, arm.owner.epoch)
                elif mode == 'publication':
                    moved = ready.with_name('substitution')
                    moved.write_bytes(ready.read_bytes())
                    moved.chmod(0o600)
                    moved.replace(ready)
                    with self.assertRaisesRegex(store_layout.LayoutFault, 'publication-unresolved'):
                        api_service._verify_recovery_publications(guard, arm, snapshot)
                else:
                    selected = checkpoint if mode == 'mismatched' else None
                    if selected is not None:
                        from dataclasses import replace
                        selected = replace(selected, operation=replace(selected.operation, key='later-key'))
                    publication = (api_service._verify_recovery_publications(guard, arm, snapshot)
                                   if snapshot is not None else None)
                    reason = 'notifier-unresolved' if mode == 'notifier' else 'operation-unproved'
                    with self.assertRaisesRegex(store_layout.LayoutFault, reason):
                        guard.recover(arm, child, selected, publication=publication)
                    if mode == 'notifier':
                        copied = directory / 'pending-readback'
                        shutil.copytree(root, copied)
                        with closing(store_layout.open_catalogue(copied)) as catalogue:
                            self.assertEqual(catalogue.execute(
                                'SELECT item_id,revision,state,attempts,next_attempt_at_ms FROM queue_notifications'
                            ).fetchall(), [('pending', 1, 'pending', 0, 0)])
                            self.assertEqual(catalogue.execute('SELECT * FROM queue_notifier_health').fetchall(),
                                             [(1, 2, 7)])
                if mode != 'recover':
                    self.assertEqual(guard.read(), arm)
            if mode == 'recover':
                self.clean_admitted_round(launcher, root, directory,
                                          service_fixture.AdmissionFixture(idle, proof))
            else:
                self.assert_preopen_refusal(launcher, root, directory)
            print(json.dumps({'installed_restart': mode, 'build': metadata['build_id'],
                              'original_epoch': arm.owner.epoch, 'pid': proc.pid,
                              'native_birth': birth, 'native_boot': boot, 'same_lock': True,
                              'exit': child.process.exitcode, 'checkpoint_sent': bool(payload),
                              'protected_operation': asdict(checkpoint.operation.admitted)
                              if mode == 'recover' else None,
                              'original_notifier_mode': arm.owner.notifier,
                              'notifier_issued_reaped_pending': notifier_pid is not None,
                              'successor_admitted': mode == 'recover'}))
        finally:
            plant.close()
            for fd in (writer, reader):
                if fd is not None:
                    os.close(fd)


def foreground_fixture_main():
    """Execute the source owner or its private child with synthetic host inputs."""
    import runpy

    from relay_engine import adt_cli, approval_seal, operator_terminal, owner_start
    from relay_engine.tests.test_owner_start import installed_key, synthetic_birth

    mode, root, key, *argv = sys.argv[1:]
    root, key = Path(root), Path(key)
    from relay_engine import account_paths
    home = root.parent.parent if root.parent.name == '.adt' else root.parent
    os.environ['HOME'] = str(home)
    account_paths.account_home = lambda: str(home)
    pub = key.with_suffix('.pub')

    def prove(message):
        return subprocess.run(['/usr/bin/ssh-keygen', '-Y', 'sign', '-f', str(key),
                               '-n', 'adt-terminal-check-v1'], input=message, check=True,
                              capture_output=True, timeout=60).stdout

    def authorize(selection):
        if mode == 'missing-signer':
            raise operator_terminal.OperatorCheckRefused('not_installed')
        return owner_start.authorize_owner_start(
            selection, owner_start.NativeIdentity.current(), prove=prove, show=lambda _: None)

    def unexpected_open(*_args, **_kwargs):
        (home / 'ordinary-open').touch()
        raise AssertionError('parent performed an ordinary Store open')

    if argv[:1] == ['child']:
        argv = argv[1:]
        arm = store_layout.IncumbentGuard.arm

        def stop_after_arm(guard, idle, owner):
            result = arm(guard, idle, owner)
            os.kill(os.getpid(), signal.SIGTERM)
            return result

        with (patch.object(store_layout, 'production_root', return_value=root),
              patch.object(approval_seal, 'production_root',
                           return_value=(home / 'birth-seal').resolve()),
              patch.object(operator_terminal, '_installed_key', return_value=installed_key(pub, None))):
            if mode == 'real-birth-later-cut':
                def cut_armed_child(guard, idle, owner):
                    arm(guard, idle, owner)
                    os.kill(os.getpid(), signal.SIGKILL)

                store_layout.IncumbentGuard.arm = cut_armed_child
            if mode == 'pre-ready':
                store_layout.IncumbentGuard.arm = stop_after_arm
                store_layout.open_catalogue = unexpected_open
                store_layout.open_ledger = unexpected_open
                store_layout.open_ledger_runtime = unexpected_open
                api_service.ApiService._publish_locator = unexpected_open
            if mode == 'witness-barrier':
                acknowledge = owner_start.witness_child_epoch

                def record_ack(*args, **kwargs):
                    acknowledge(*args, **kwargs)
                    (home / 'witness-acknowledged').touch()

                owner_start.witness_child_epoch = record_ack
            if mode in ('real-birth-serving', 'recovered-restart'):
                serve = api_service.ApiService.serve_forever

                def report_join(service):
                    try:
                        service_fixture.wait_for_served(service, P)
                    except AssertionError as error:
                        (home / 'served').write_text(str(error))
                        raise
                    (home / 'served').write_text(str(os.getpid()))
                    return serve(service)

                api_service.ApiService.serve_forever = report_join
            if mode == 'lost-return':
                api_service._write_private_frame = lambda fd, *_: os.close(fd)
            raise SystemExit(adt_cli.main(argv))

    class TracedChild(subprocess.Popen):
        def send_signal(self, signum):
            if signum in (signal.SIGTERM, signal.SIGINT):
                with (home / 'forwarded').open('a') as log:
                    print(int(signum), file=log)
            super().send_signal(signum)

    def launch(command, **options):
        child = TracedChild([sys.executable, '-c',
                            'from relay_engine.tests.test_operator_daemon_join import foreground_fixture_main;'
                            'foreground_fixture_main()', mode, str(root), str(key), 'child', *command], **options)
        try:
            birth, boot = lifecycle_paths._native_identity(child.pid)
        except (OSError, ValueError, IndexError):
            birth = boot = None
        marker = home / 'child'
        temporary = marker.with_suffix('.tmp')
        temporary.write_text(json.dumps({'owner_pid': os.getpid(), 'pid': child.pid,
                                         'birth': birth, 'boot': boot}))
        temporary.replace(marker)
        if mode == 'spawn-barrier':
            limit = time.monotonic() + 60
            while not (home / 'release-spawn').exists():
                if time.monotonic() >= limit:
                    child.kill()
                    child.wait()
                    raise RuntimeError('test did not release spawn')
                time.sleep(0.01)
        return child

    read_child_epoch = owner_start.read_child_epoch

    def at_witness(*args, **kwargs):
        (home / 'witness-pending').touch()
        deadline = time.monotonic() + 60
        while not (home / 'release-witness').exists():
            if time.monotonic() >= deadline:
                raise AssertionError('test did not release witness')
            time.sleep(0.01)
        return read_child_epoch(*args, **kwargs)

    actual_run_owner = owner_start.run_owner

    def run_owner(root_arg, project, **options):
        birth = owner_start.production_birth if mode.startswith('real-birth') else synthetic_birth
        options.update(authorize=authorize, launch=launch, birth_provider=birth)
        return actual_run_owner(root_arg, project, **options)

    adt = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))
    with (patch.object(store_layout, 'production_root', return_value=root),
          patch.object(operator_terminal, '_installed_key', return_value=installed_key(pub, None)),
          patch.object(owner_start, 'run_owner', side_effect=run_owner)):
        if mode.startswith('real-birth'):
            from relay_engine import approval_seal
            approval_seal.production_root = lambda: home / 'birth-seal'
        if mode in ('real-birth-cut', 'real-birth-after-project', 'real-birth-empty-catalogue'):
            materialize = store_layout.IncumbentGuard._materialize_birth

            def interrupt(guard, *args, **kwargs):
                if mode == 'real-birth-after-project':
                    materialize(guard, *args, **kwargs)
                if mode == 'real-birth-empty-catalogue':
                    store_layout.catalogue_path(root).touch(mode=0o600)
                os.kill(os.getpid(), signal.SIGKILL)

            store_layout.IncumbentGuard._materialize_birth = interrupt
        if mode == 'recovered-restart':
            store_layout.open_catalogue = unexpected_open
            store_layout.open_ledger = unexpected_open
        if mode == 'witness-barrier':
            owner_start.read_child_epoch = at_witness
        raise SystemExit(adt_cli.main(argv, groups=(adt['_engine_owner_group'](),)))


class IsolatedParentTests(_AbsoluteChildEnvironmentCase):
    def setUp(self):
        super().setUp()
        from relay_engine import owner_start

        self.parent = owner_start
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='iso-', dir='/tmp'))).resolve()
        self.root = self.base / 'store'
        self.seal_root = self.base / 'seal'
        self.receipts = self.base / '.adt-owner' / 'receipts'
        self.receipts.parent.mkdir(mode=0o700)
        self.receipts.mkdir(mode=0o700)
        self.home = self.base / 'home'
        self.home.mkdir(mode=0o700)
        owner_home.fixture(self, self.home)
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), TMPDIR=str(self.base), XDG_RUNTIME_DIR=''))
        self.children = []
        self.ready = []

    def launch(self, argv, **kwargs):
        self.assertEqual(argv, ['engine', 'serve', '--store-root', str(self.root),
                                '--seal-root', str(self.seal_root)])
        self.assertNotIn('ADT_PRIVATE_START_SOCKET', kwargs['env'])
        self.assertEqual(len(kwargs['pass_fds']), 2)
        self.assertIs(type(kwargs['stdout']), int)
        self.assertNotIn(kwargs['stdout'], kwargs['pass_fds'])
        self.assertTrue(stat.S_ISFIFO(os.fstat(kwargs['stdout']).st_mode))
        tool = Path(api_client.__file__).resolve().parents[1] / 'adt'
        return self._launch_captured([sys.executable, str(tool), *argv], **kwargs)

    def _launch_captured(self, argv, **kwargs):
        stderr = self.enterContext(tempfile.TemporaryFile(dir=self.base))
        child = subprocess.Popen(argv, stderr=stderr, **kwargs)
        child._fixture_stderr = stderr
        self.children.append(child)
        self.addCleanup(self.reap, child)
        return child

    def _child_stderr(self, child=None):
        child = self.children[-1] if child is None else child
        fd = child._fixture_stderr.fileno()
        return f'daemon stderr={os.pread(fd, os.fstat(fd).st_size, 0)!r}'

    @staticmethod
    def reap(child):
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        if child.stdout is not None:
            child.stdout.close()

    def stop_when_ready(self, line):
        if Path(line).name != 'ready.json':
            return
        ready = api_client.read_ready_file(line)
        self.ready.append(ready)
        self.children[-1].send_signal(signal.SIGTERM)

    def run_parent(self, *, initialize=True, launch=None, show=None, declared=()):
        return self.parent.run_isolated(
            self.root, P, seal_root=self.seal_root, initialize=initialize, project_name='selected' if initialize else None,
            launch=self.launch if launch is None else launch,
            show=self.stop_when_ready if show is None else show, declared=declared)

    def receipt_path(self):
        return self.receipts / self.parent._receipt_name(self.root, P)

    def test_first_start_births_serves_and_retains(self):
        self.assertEqual(self.run_parent(), 0)
        self.assertEqual(self.children[-1].returncode, 0, self._child_stderr())
        self.assertEqual(len(self.ready), 1)
        first, proof = store_layout._decode_idle_receipt(self.receipt_path().read_bytes())
        self.assertEqual((first.project, proof.kind), (P, 'retirement'))
        self.assertEqual(self.run_parent(initialize=False), 0)
        self.assertEqual(self.children[-1].returncode, 0, self._child_stderr())
        self.assertEqual(len(self.ready), 2)
        second, proof = store_layout._decode_idle_receipt(self.receipt_path().read_bytes())
        self.assertEqual((second.root, second.lock, second.store, second.project),
                         (first.root, first.lock, first.store, first.project))
        self.assertEqual(proof.kind, 'retirement')
        self.assertNotEqual(self.ready[0].pid, self.ready[1].pid)

    def test_ready_descriptors_close_when_launch_refuses(self):
        pipe = os.pipe
        opened = []

        def observe_pipe():
            pair = pipe()
            opened.append(pair)
            return pair

        def refuse(_argv, **kwargs):
            self.assertEqual(len(opened), 3)
            self.assertEqual(kwargs['stdout'], opened[-1][1])
            raise OSError('fixture launch refused')

        with patch.object(os, 'pipe', side_effect=observe_pipe):
            with self.assertRaisesRegex(OSError, 'fixture launch refused'):
                self.run_parent(launch=refuse)
        for pair in opened:
            for fd in pair:
                with self.assertRaises(OSError):
                    os.fstat(fd)

    @contextmanager
    def _g12_client(self, ready, expected_instance):
        registry, digest = api_client._registry_and_digest()
        with closing(network.socket(network.AF_UNIX, network.SOCK_STREAM)) as sock:
            sock.settimeout(60)
            sock.connect(ready.socket)
            client = api_client.ApiClient(sock, registry, digest)
            reply = client._discover(ready, instance=expected_instance, deadline=time.monotonic() + 5)
            yield client, reply

    def _g12_cleanup(self, ready, child):
        self.assertEqual(child.wait(timeout=5), 0, self._child_stderr(child))
        with self.assertRaises(ProcessLookupError):
            os.killpg(child.pid, 0)
        self.assertFalse(Path(ready.path).exists())
        self.assertFalse(Path(ready.socket).exists())
        self.assertFalse(Path(ready.path).parent.exists())

    def _g12_second_root(self, first_ready, first_lock):
        other = self.base / 'other'
        tools = Path(api_client.__file__).resolve().parents[1]
        # Use an independent owner so each direct child retains its own signal handler.
        program = r"""
import subprocess, sys
from pathlib import Path
from relay_engine import owner_start
root, project, adt = sys.argv[1:]
def launch(command, **options):
    return subprocess.Popen([sys.executable, adt, *command], **options)
sys.exit(owner_start.run_isolated(Path(root), project, seal_root=Path(root).with_name('other-seal'),
                                 initialize=True, project_name='other',
                                 launch=launch, show=lambda line: print(line, flush=True)))
"""
        env = dict(os.environ, PYTHONPATH=str(tools))
        owner = self._launch_captured(
            [sys.executable, '-B', '-c', program, str(other), P, str(tools / 'adt')],
            env=env, stdout=subprocess.PIPE)
        try:
            self.assertTrue(select.select([owner.stdout], [], [], TEST_PROGRESS_S)[0], 'other ready timed out')
            ready = api_client.read_ready_file(os.fsdecode(owner.stdout.readline().strip()))
            self.assertNotEqual(ready.socket, first_ready.socket)
            self.assertNotEqual(ready.store_id, first_ready.store_id)
            self.assertNotEqual(store_layout._inode((other / store_layout._INCUMBENT_LOCK).stat()), first_lock)
            with self._g12_client(ready, None) as (_, reply):
                self.assertEqual(reply['store_kind'], 'isolated')
            with self._g12_client(first_ready, None) as (_, reply):
                self.assertEqual(reply['store_kind'], 'isolated')
        finally:
            if owner.poll() is None:
                owner.send_signal(signal.SIGTERM)
            owner.communicate(timeout=60)
        self.assertEqual(owner.returncode, 0, self._child_stderr(owner))

    def test_original_child_stop_and_reacquire(self):
        keys = {}
        fixture = service_fixture.admitted_store_fixture(
            self.root, P, project_name='Selected', seal_root=self.seal_root,
            seed=lambda root: service_fixture.seed_service_store(root, keys, itertools.count(1)))
        frame = store_layout._encode_idle_receipt(*fixture.receipt)
        with store_layout.IncumbentGuard.acquire(self.root, expected_lock=fixture.idle.lock) as guard:
            guard.verify_idle(*fixture.receipt)
            self.parent._retain_selected_receipt(self.root, P, frame,
                                                 check_idle=lambda: guard._current(fixture.idle))
        key = api_client.SeatKey(**keys['planner'])
        observe = self.parent._observe_isolated
        sightings = []

        def witnessed(*args, **kwargs):
            witness = observe(*args, **kwargs)
            sightings.append(witness[0])
            return witness

        def exercise(line):
            if Path(line).name != 'ready.json':
                return
            ready = api_client.read_ready_file(line)
            self.ready.append(ready)
            expected = UUID(sightings[-1].owner.epoch).hex
            with self._g12_client(ready, expected) as (client, reply):
                self.assertEqual(reply['runtime_instance_id'], expected)
                identified = client.identify(key)
                self.assertIsInstance(identified, dict)
                session = client.sign_in(key, 'codex', 'g12-fixture', str(uuid4()))
                self.assertIsInstance(session, dict)
                result = client.call('relay.submit', {
                    'draft_base64': base64.b64encode(draft(to='platform.implementer')).decode(),
                    'submission_key': str(uuid4()),
                })
                self.assertIsInstance(result, dict)
                self.assertIn('relay_id', result)
            with self.assertRaisesRegex(self.parent.StartupRefused, '^receipt-unproved$') as blocked:
                self.run_parent(initialize=False, launch=lambda *_a, **_kw: self.fail('second launch'))
            self.assertIsInstance(blocked.exception.__cause__, store_layout.LayoutFault)
            self.assertEqual(blocked.exception.__cause__.cause, 'store-locked')
            try:
                self._g12_second_root(ready, fixture.idle.lock)
            finally:
                next(child for child in self.children if child.pid == ready.pid).send_signal(signal.SIGTERM)

        with patch.object(self.parent, '_observe_isolated', side_effect=witnessed):
            self.assertEqual(self.run_parent(initialize=False, show=exercise), 0)
            retained = self.parent._read_selected_receipt(self.root, P)
            idle, proof = store_layout._decode_idle_receipt(retained)
            self.assertEqual(proof.prior_epoch, sightings[0].owner.epoch)
            with store_layout.IncumbentGuard.acquire(self.root, expected_lock=fixture.idle.lock) as guard:
                guard.verify_idle(idle, proof)
            original = self.ready[0]
            child = next(child for child in self.children if child.pid == original.pid)
            self._g12_cleanup(original, child)
            lock_path = self.root / store_layout._INCUMBENT_LOCK
            script = """
import fcntl, json, os, sys
fd = os.open(sys.argv[1], os.O_RDWR)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    st = os.fstat(fd)
    print(json.dumps([st.st_dev, st.st_ino]))
finally:
    os.close(fd)
"""
            observed = subprocess.check_output([sys.executable, '-c', script, str(lock_path)], timeout=60)
            self.assertEqual(tuple(json.loads(observed)), fixture.idle.lock)
            old = UUID(sightings[0].owner.epoch).hex

            def successor(line):
                if Path(line).name != 'ready.json':
                    return
                ready = api_client.read_ready_file(line)
                self.assertEqual(ready.store_id, original.store_id)
                new = UUID(sightings[-1].owner.epoch).hex
                self.assertNotEqual(new, old)
                with self._g12_client(ready, new) as (_, reply):
                    self.assertEqual(reply['runtime_instance_id'], new)
                with self.assertRaisesRegex(api_client.EndpointUnavailable, 'endpoint_mismatch'):
                    with self._g12_client(ready, old):
                        self.fail('old tuple was admitted')
                self.stop_when_ready(line)

            self.assertEqual(self.run_parent(initialize=False, show=successor), 0)
            self._g12_cleanup(self.ready[-1], self.children[-1])
            print(json.dumps({'g12_stop_witness': {
                'original_pid': original.pid, 'original_instance': old,
                'successor_pid': self.ready[-1].pid, 'successor_instance': UUID(sightings[-1].owner.epoch).hex,
                'native_exit': child.returncode, 'signal': 'SIGTERM',
                'original_lock': fixture.idle.lock, 'reacquired_lock': json.loads(observed),
                'ready': original.path, 'endpoint': original.socket, 'runtime_disposition': 'removed',
                'same_root_refused': True, 'simultaneous_distinct_root': True,
            }}, sort_keys=True), flush=True)

    def test_early_signal_and_failed_stop_controls(self):
        read_ready = self.parent._isolated_ready_path

        def request_before_ready(*args):
            signal.raise_signal(signal.SIGTERM)
            return read_ready(*args)

        def early_launch(_argv, **kwargs):
            script = 'import time; time.sleep(20)'
            return self._launch_captured([sys.executable, '-c', script], **kwargs)

        with (patch.object(self.parent, '_isolated_ready_path', side_effect=request_before_ready),
              patch.object(self.parent, '_observe_isolated', side_effect=AssertionError('unexpected handshake'))):
            with self.assertRaisesRegex(self.parent.StartupRefused, '^retirement-incomplete$') as early:
                self.run_parent(launch=early_launch)
        early_detail = early.exception.detail
        self.assertEqual(early_detail['inner_reason'], 'startup-stopped')
        self.assertEqual(early_detail['child_exit_status'], -signal.SIGTERM, self._child_stderr())
        self.assertEqual(early_detail['retirement_bytes'], b'')
        self.assertNotIn('ready_path', early_detail)
        lock = store_layout._inode((self.root / store_layout._INCUMBENT_LOCK).stat())
        with store_layout.IncumbentGuard.acquire(self.root, expected_lock=lock):
            self.assertFalse((self.root / lifecycle_paths._LIVE_LOCATOR).exists())

        def kill_after_witness(line):
            if Path(line).name == 'ready.json':
                ready = api_client.read_ready_file(line)
                self.ready.append(ready)
                self.children[-1].kill()

        with self.assertRaisesRegex(self.parent.StartupRefused, '^retirement-incomplete$') as stopped:
            self.run_parent(initialize=False, show=kill_after_witness)
        failed = stopped.exception.detail
        self.assertEqual((failed['branch'], failed['child_exit_status']),
                         ('child-nonzero-exit', -signal.SIGKILL), self._child_stderr())
        self.assertEqual(failed['retirement_bytes'], b'')
        ready = self.ready[-1]
        self.assertEqual(failed['ready_path'], ready.path)
        self.assertEqual(failed['witness'].idle[1], lock)
        self.assertEqual(failed['witness'].owner.pid, ready.pid)
        # Unclean loss leaves the owned runtime members. This is not graceful cleanup.
        self.assertTrue(Path(ready.path).is_file())
        self.assertTrue(Path(ready.socket).is_socket())
        with store_layout.IncumbentGuard.acquire(self.root, expected_lock=lock):
            self.assertEqual(self.children[-1].returncode, -signal.SIGKILL, self._child_stderr())
        print(json.dumps({'g12_incomplete_stop_witness': {
            'early': {'classification': early.exception.reason, 'native_exit': early_detail['child_exit_status'],
                      'inner_reason': early_detail['inner_reason'], 'endpoint': 'unpublished'},
            'forced': {'classification': stopped.exception.reason, 'native_exit': failed['child_exit_status'],
                       'branch': failed['branch'], 'holder': ready.pid, 'lock': lock,
                       'ready': ready.path, 'endpoint': ready.socket, 'runtime_disposition': 'retained'},
        }}, sort_keys=True), flush=True)

    def test_witness_comes_from_the_live_child(self):
        from dataclasses import replace
        from uuid import UUID

        seen = []
        retain = self.parent._retain_isolated_retirement

        def capture(selection, frame, witness):
            seen.append((selection, frame, witness))
            retain(selection, frame, witness)

        replies = []
        discover = api_client.ApiClient._discover

        def handshake(client, *args, **kwargs):
            reply = discover(client, *args, **kwargs)
            replies.append(reply)
            return reply

        with (patch.object(self.parent, '_retain_isolated_retirement', side_effect=capture),
              patch.object(api_client.ApiClient, '_discover', handshake)):
            self.assertEqual(self.run_parent(), 0)
        [(selection, frame, witness)] = seen
        [reply] = replies
        owner = witness.owner
        self.assertEqual(owner.epoch, str(UUID(hex=reply['runtime_instance_id'])))
        self.assertEqual(owner.runtime, str(Path(self.ready[0].path).parent))
        self.assertEqual((owner.notifier, owner.pid), ('off', self.children[-1].pid))
        path = self.receipt_path()
        before, identity = path.read_bytes(), path.stat()
        idle, proof = store_layout._decode_idle_receipt(frame)
        mismatches = {'epoch': str(uuid4()), 'pid': owner.pid + 1, 'birth': 'other birth',
                      'boot': 'other boot', 'runtime': str(self.base), 'notifier': 'configured'}
        with patch.object(store_layout.IncumbentGuard, 'acquire',
                          side_effect=AssertionError('mismatch reached the guard')):
            for key, value in mismatches.items():
                with self.subTest(key=key):
                    evidence = json.loads(proof.evidence)
                    evidence['arm']['owner'][key] = value
                    altered = replace(proof, evidence=store_layout._canonical_frame(evidence))
                    changed = store_layout._encode_idle_receipt(
                        replace(idle, disposition=altered.summary()), altered)
                    with self.assertRaisesRegex(self.parent.StartupRefused, '^retirement-unproved$'):
                        retain(selection, changed, witness)
            altered = replace(proof, project=str(uuid4()))
            changed = store_layout._encode_idle_receipt(
                replace(idle, project=altered.project, disposition=altered.summary()), altered)
            with self.assertRaisesRegex(self.parent.StartupRefused, '^retirement-unproved$'):
                retain(selection, changed, witness)
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(os.path.samestat(path.stat(), identity))

    def test_witness_refusals_before_any_retirement(self):
        from dataclasses import replace

        read = api_client.read_ready_file
        discover = api_client.ApiClient._discover
        native_read = self.parent.NativeIdentity.read
        original_stat = os.stat

        def socket_stat(field, value):
            def changed(path, *args, **kwargs):
                info = original_stat(path, *args, **kwargs)
                if path == 'api.sock' and kwargs.get('dir_fd') is not None:
                    values = list(info)
                    values[field] = value
                    return os.stat_result(values)
                return info
            return patch.object(os, 'stat', side_effect=changed)

        native_count = 0

        def wrong_birth(pid):
            nonlocal native_count
            native = native_read(pid)
            native_count += 1
            if native_count == 2:
                return native._replace(birth='other birth')
            return native

        cases = {
            'regular api.sock': socket_stat(0, stat.S_IFREG | 0o600),
            'foreign api.sock': socket_stat(4, os.geteuid() + 1),
            'wrong peer pid': patch.object(self.parent, '_peer', return_value=os.getpid()),
            'wrong peer birth': patch.object(self.parent.NativeIdentity, 'read', side_effect=wrong_birth),
        }
        for field, value in {'pid': os.getpid(), 'store_id': str(uuid4()),
                             'socket': str(self.base / 'other.sock'), 'build_id': '0' * 64,
                             'schema_digest': '0' * 64}.items():
            cases['ready ' + field] = patch.object(
                api_client, 'read_ready_file',
                side_effect=lambda file, key=field, item=value: replace(read(file), **{key: item}))
        for field, value in {'store_kind': 'production', 'store_id': str(uuid4()),
                             'build_id': '0' * 64, 'schema_digest': '0' * 64}.items():
            def changed_reply(client, *args, key=field, item=value, **kwargs):
                return {**discover(client, *args, **kwargs), key: item}
            cases['handshake ' + field] = patch.object(api_client.ApiClient, '_discover', changed_reply)
        for index, (label, change) in enumerate(cases.items()):
            with self.subTest(label=label):
                self.root = self.base / f'store-{index}'
                self.seal_root = self.base / f'seal-{index}'
                self.assertEqual(self.run_parent(), 0)
                path = self.receipt_path()
                before, identity = path.read_bytes(), path.stat()
                ready_count = len(self.ready)
                with change, self.assertRaises(self.parent.StartupRefused) as failed:
                    self.run_parent(initialize=False)
                self.assertEqual(failed.exception.reason, 'retirement-unproved')
                self.assertEqual(self.children[-1].returncode, failed.exception.detail['child_exit_status'],
                                 self._child_stderr())
                returned = failed.exception.detail['retirement_bytes']
                self.assertEqual(store_layout._decode_idle_receipt(returned)[1].kind, 'retirement')
                self.assertNotIn('witness', failed.exception.detail)
                self.assertEqual(len(self.ready), ready_count)
                self.assertEqual(path.read_bytes(), before)
                self.assertTrue(os.path.samestat(path.stat(), identity))

    def add_project(self, *, seal=None):
        from relay_engine import approval_seal, store_create, store_steps

        with approval_seal.install_for_root(seal or self.seal_root, clock_ms=lambda: 1, report=lambda *_: None):
            other = store_create.create_project(store_steps.DirectTurns(self.root), 'other', now_ms=2).project_id
        return other

    def test_declared_route_after_real_import_restarts(self):
        from relay_engine.tests.test_store_cli import TestMigrationCommands
        from relay_engine.tests.test_store_migrate import NOW_MS, QuietClock

        self.assertEqual(self.run_parent(), 0)
        # An earlier test can leave tempfile pointing at a deleted workspace.
        self.enterContext(patch.object(tempfile, 'tempdir', str(self.base)))
        move = TestMigrationCommands()
        self.addCleanup(move.doCleanups)
        move.setUp()
        _, _, legacy = move.fixtures.fixture('declared')
        previous = os.umask(0o022)
        try:
            with patch('time.time_ns', return_value=NOW_MS * 1_000_000):
                status, out = move.command(self.root, 'start', 'fixture', str(legacy))
            self.assertEqual(status, 0, out)
            job, = (self.root / 'migrations').iterdir()
            move.fixtures.file_final_notice(legacy)
            clock = QuietClock()
            with (patch('time.sleep', clock.sleep), patch('time.monotonic', clock.monotonic),
                  patch('time.time_ns', return_value=(NOW_MS + 2000) * 1_000_000)):
                status, out = move.command(self.root, 'continue', job.name, '--seal-root',
                                           str(self.seal_root), answers='f\nyes\n')
            self.assertEqual(status, 0, out)
        finally:
            os.umask(previous)
        phase, data = move.fixtures.checkpoint(self.root, job.name)
        self.assertEqual(phase, 'cutover')
        other = data['project_id']
        launches = len(self.children)
        with self.observe_project(other) as states:
            try:
                self.assertEqual(self.run_parent(initialize=False, declared=(other,)), 0)
            except self.parent.StartupRefused as error:
                # Distinguish the original migration fault from a failure after launch.
                self.assertEqual(len(self.children), launches)
                self.assertEqual(error.reason, 'startup_project_routes')
                self.assertIsInstance(error.__cause__, store_layout.LayoutFault)
                self.assertEqual(error.__cause__.cause, 'incumbent-invalid')
                self.assertEqual(stat.S_IMODE(store_layout.ledger_path(self.root, other).stat().st_mode), 0o644)
                raise
        self.assertEqual(len(self.ready), 2)
        self.assertEqual(states[-1], 'served')
        self.assertEqual(self.children[-1].returncode, 0, self._child_stderr())
        idle, proof = store_layout._decode_idle_receipt(self.receipt_path().read_bytes())
        self.assertEqual((idle.project, proof.kind), (P, 'retirement'))

    def test_declared_route_restarts(self):
        self.assertEqual(self.run_parent(), 0)
        other = self.add_project()
        with self.observe_project(other) as states:
            self.assertEqual(self.run_parent(initialize=False, declared=(other,)), 0)
        self.assertEqual(states[-1], 'served')
        self.assertEqual(len(self.ready), 2)
        idle, proof = store_layout._decode_idle_receipt(self.receipt_path().read_bytes())
        self.assertEqual((idle.project, proof.kind), (P, 'retirement'))

    def assert_prelaunch_refusal(self, *projects, initialize=False):
        launches = len(self.children)
        with self.assertRaisesRegex(self.parent.StartupRefused, '^startup_project_routes$') as failure:
            self.run_parent(initialize=initialize, declared=projects)
        self.assertEqual(len(self.children), launches)
        return failure.exception

    def test_declared_route_not_active_refuses(self):
        self.run_parent()
        missing = str(uuid4())
        error = self.assert_prelaunch_refusal(missing)
        self.assertEqual(error.detail, {'active_projects': (P,), 'declared': (missing,)})

    def test_declared_route_invalid_refuses(self):
        self.assert_prelaunch_refusal(str(uuid4()), initialize=True)
        self.assertFalse(self.root.exists())
        self.run_parent()
        other = self.add_project()
        for projects in ((other, P), (other, other), (other, 'invalid')):
            with self.subTest(projects=projects):
                self.assert_prelaunch_refusal(*projects)

    def test_declared_ledger_wrong_project_refuses(self):
        self.run_parent()
        other = self.add_project()
        shutil.copyfile(store_layout.ledger_path(self.root, P), store_layout.ledger_path(self.root, other))
        error = self.assert_prelaunch_refusal(other)
        self.assertIsInstance(error.__cause__, store_layout.LayoutFault)
        self.assertEqual(error.detail, {'declared_project': other, 'store_cause': 'member-unproved'})

    def test_declared_members_change_refuses(self):
        self.run_parent()
        other = self.add_project()
        ledger = store_layout.ledger_path(self.root, other)
        original = store_layout.IncumbentGuard._protected_read
        changed = []

        def replace_after_read(guard, store, project, *args, **kwargs):
            value = original(guard, store, project, *args, **kwargs)
            if project == other:
                shutil.copy2(ledger, self.base / 'replacement')
                os.replace(self.base / 'replacement', ledger)
                changed.append(project)
            return value

        with patch.object(store_layout.IncumbentGuard, '_protected_read', replace_after_read):
            error = self.assert_prelaunch_refusal(other)
        self.assertEqual(error.detail, {'declared_project': other, 'store_cause': 'member-changed'})
        self.assertEqual(changed, [other])

    def assert_live_refusal(self, other):
        with self.assertRaises(self.parent.StartupRefused) as failure:
            self.run_parent(initialize=False, declared=(other,))
        self.assertIn(failure.exception.reason, ('retirement-unproved', 'retirement-incomplete'))
        self.assertEqual(failure.exception.detail['inner_reason'], 'startup_project_routes')
        self.assertIn('witness', failure.exception.detail)
        self.assertEqual(len(self.ready), 1)

    def test_declared_after_ready_route_refuses(self):
        self.run_parent()
        other = self.add_project()
        routes = store_layout.project_routes

        def extra_after_launch(conn):
            rows = routes(conn)
            if len(self.children) == 2:
                extra = str(uuid4())
                rows.append(store_layout.ProjectRoute(extra, 'extra', 'active',
                                                      store_layout.ledger_path(self.root, extra)))
            return rows

        with patch.object(store_layout, 'project_routes', extra_after_launch):
            self.assert_live_refusal(other)

    @contextmanager
    def observe_project(self, other, release=None):
        from relay_engine import lifecycle_state

        states = []
        probe = lifecycle_state.probe_ready_status

        def record(*args, **kwargs):
            result = probe(*args, **kwargs)
            self.assertEqual(result.outcome, 'answered')
            states.append(next(row['state'] for row in result.status['projects'] if row['project_id'] == other))
            if release is not None and len(states) == 1:
                os.write(release, b'1')
            return result

        with patch.object(lifecycle_state, 'probe_ready_status', record):
            yield states

    def test_declared_stopped_refuses(self):
        self.run_parent()
        other = self.add_project()
        with closing(store_layout.open_catalogue(self.root)) as conn, conn:
            store_layout.record_stop(conn, 'project', other, 'operator')
        with self.observe_project(other) as states:
            self.assert_live_refusal(other)
        self.assertEqual(states, ['stopped'])

    def test_declared_held_refuses(self):
        self.run_parent()
        # Bind only this project to a different seal root. The child has no pointer for it.
        other = self.add_project(seal=self.base / 'other-seal')
        with self.observe_project(other) as states:
            self.assert_live_refusal(other)
        self.assertEqual(states[-1], 'held')
        self.assertNotIn('held', states[:-1])

    def test_declared_served_after_delayed_join(self):
        self.run_parent()
        other = self.add_project()
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        # Release the real writer join only after the first status answer.
        script = """
import os, runpy, sys
from relay_engine.api_writer import StoreWriter
original = StoreWriter._run_join
def delayed(self, slot):
    if slot.project_id == OTHER:
        os.read(READER, 1)
    return original(self, slot)
StoreWriter._run_join = delayed
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        def launch(argv, **kwargs):
            kwargs['pass_fds'] += (reader,)
            tool = Path(api_client.__file__).resolve().parents[1] / 'adt'
            program = f'OTHER = {other!r}; READER = {reader}\n' + script
            return self._launch_captured([sys.executable, '-c', program, str(tool), *argv], **kwargs)

        with self.observe_project(other, writer) as states:
            self.assertEqual(self.run_parent(initialize=False, declared=(other,), launch=launch), 0)
        self.assertEqual((states[0], states[-1]), ('not_served_yet', 'served'))

    def test_other_active_route_refuses_before_launch(self):
        from contextlib import closing

        self.assertEqual(self.run_parent(), 0)
        other = str(uuid4())
        with closing(store_layout.open_catalogue(self.root)) as conn, conn:
            store_layout.reserve_project(conn, other, 'Other', 1)
            store_layout.activate_project(conn, other)
        path = self.receipt_path()
        before, identity = path.read_bytes(), path.stat()
        launches = len(self.children)
        with self.assertRaisesRegex(self.parent.StartupRefused, '^startup_project_routes$') as failed:
            self.run_parent(initialize=False)
        self.assertEqual(set(failed.exception.detail['active_projects']), {P, other})
        self.assertEqual(len(self.children), launches)
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(os.path.samestat(path.stat(), identity))

    def fixture_launch(self, *, stdout='', retirement=b'', status=0):
        def launch(argv, **kwargs):
            program = ('import os,sys;'
                       'os.read(int(os.environ["ADT_PRIVATE_IDLE_FD"]),65537);'
                       'os.write(int(os.environ["ADT_PRIVATE_RETIREMENT_FD"]),bytes.fromhex(sys.argv[1]));'
                       'sys.stdout.write(sys.argv[2]);'
                       'sys.exit(int(sys.argv[3]))')
            return self._launch_captured(
                [sys.executable, '-c', program, retirement.hex(), stdout, str(status)], **kwargs)
        return launch

    def assert_retained_failure(self, launch, reason, returned):
        self.assertEqual(self.run_parent(), 0)
        path = self.receipt_path()
        before = path.read_bytes()
        identity = path.stat()
        ready_count = len(self.ready)
        with self.assertRaises(self.parent.StartupRefused) as failed:
            self.run_parent(initialize=False, launch=launch)
        self.assertEqual(failed.exception.reason, reason)
        self.assertEqual(failed.exception.detail['retirement_bytes'], returned)
        self.assertIsNotNone(self.children[-1].returncode, self._child_stderr())
        self.assertEqual(failed.exception.detail['child_exit_status'], self.children[-1].returncode,
                         self._child_stderr())
        self.assertEqual(len(self.ready), ready_count)
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(os.path.samestat(path.stat(), identity))

    def test_no_witness_with_returned_bytes(self):
        self.assert_retained_failure(self.fixture_launch(retirement=b'fixture retirement'),
                                     'retirement-unproved', b'fixture retirement')

    def test_bad_runtime_folder_keeps_returned_bytes(self):
        runtime = self.base / 'not-private'
        runtime.mkdir(mode=0o755)
        runtime.chmod(0o755)
        self.assert_retained_failure(
            self.fixture_launch(stdout=str(runtime / 'ready.json') + '\n', retirement=b'bad folder'),
            'retirement-unproved', b'bad folder')

    def test_no_retirement_returned(self):
        self.assert_retained_failure(self.fixture_launch(), 'retirement-incomplete', b'')

    def test_bounded_failure_keeps_evidence(self):
        start = time.monotonic()
        self.assert_retained_failure(self.fixture_launch(retirement=b'partial evidence', status=7),
                                     'retirement-unproved', b'partial evidence')
        self.assertLess(time.monotonic() - start, 15)


class ForegroundOwnerTests(_AbsoluteChildEnvironmentCase):
    def setUp(self):
        super().setUp()
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(dir='/tmp'))).resolve()
        self.temp = self.base / 'tmp'
        self.temp.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, TMPDIR=str(self.temp)))
        owner_home.fixture(self, self.base)
        self.root = self.base / '.adt' / 'store'
        self.receipts = self.base / '.adt-owner' / 'receipts'
        self.receipts.parent.mkdir(mode=0o700)
        self.receipts.mkdir(mode=0o700)
        self.key = self.base / 'signer'
        subprocess.run(['/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(self.key)],
                       check=True, capture_output=True, timeout=60)

    def _command(self, mode, initialize=True, project=P):
        command = [sys.executable, '-c',
                   'from relay_engine.tests.test_operator_daemon_join import foreground_fixture_main;'
                   'foreground_fixture_main()', mode, str(self.root), str(self.key),
                   'engine', 'run', '--store-root', str(self.root), '--project-id', project]
        if initialize:
            command += ['--initialize', '--project-name', 'selected-project']
        return command

    def _wait(self, observation, *, timeout=TEST_PROGRESS_S):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = observation()
            if result:
                return result
            time.sleep(0.015)
        self.fail('foreground fixture did not reach the requested cut')

    def _receipt(self):
        files = list(self.receipts.iterdir())
        self.assertEqual(len(files), 1)
        return files[0].read_bytes()

    def _arm(self):
        return store_layout.IncumbentGuard._parse_record(
            (self.root / store_layout._INCUMBENT).read_bytes())

    def _child_pid(self):
        path = self.base / 'child'
        return self._wait(lambda: json.loads(path.read_bytes())['pid'] if path.exists() else None)

    @staticmethod
    def _file_snapshot(path, limit, parse):
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return {'state': 'unavailable', 'reason': 'not a regular file'}
                raw = stream.read(limit + 1)
            if len(raw) > limit:
                return {'state': 'unavailable', 'reason': 'size limit'}
            return {'state': 'present', 'value': parse(raw)}
        except FileNotFoundError:
            return {'state': 'absent'}
        except Exception as exc:
            return {'state': 'unavailable', 'reason': repr(exc)}

    def _marker_snapshot(self):
        return self._file_snapshot(self.base / 'child', 1024, json.loads)

    @staticmethod
    def _child_identity(marker):
        if marker.get('state') != 'present':
            return marker['state']
        try:
            row = marker['value']
            pid = row['pid']
            recorded = row['birth'], row['boot']
            if type(pid) is not int or not 0 < pid < 2**31 or None in recorded:
                return 'unavailable'
            os.kill(pid, 0)
            live = lifecycle_paths._native_identity(pid)
            return 'matching-live-identity' if live == recorded else 'different-identity'
        except ProcessLookupError:
            return 'not-present'
        except (OSError, ValueError, IndexError, KeyError, TypeError):
            return 'unavailable'

    def _arm_snapshot(self):
        return self._file_snapshot(self.root / store_layout._INCUMBENT, 16 * 1024,
                                   lambda raw: asdict(store_layout.IncumbentGuard._parse_record(raw)))

    def _receipt_snapshot(self):
        def summarize(raw):
            idle, proof = store_layout._decode_idle_receipt(raw)
            try:
                arm = json.loads(proof.evidence).get('arm')
            except (ValueError, AttributeError, RecursionError):
                arm = 'unavailable'
            return {'record': asdict(idle), 'prior_epoch': proof.prior_epoch, 'prior_arm': arm}

        try:
            with os.scandir(self.receipts) as entries:
                names = [entry.name for entry in itertools.islice(entries, 5)]
            if len(names) > 4:
                return {'state': 'unavailable', 'reason': 'more than four receipts'}
            if not names:
                return {'state': 'absent'}
            return {'state': 'present', 'files': {
                name: self._file_snapshot(self.receipts / name, store_layout._IDLE_RECEIPT_LIMIT,
                                          summarize)
                for name in sorted(names)
            }}
        except FileNotFoundError:
            return {'state': 'absent'}
        except OSError as exc:
            return {'state': 'unavailable', 'reason': repr(exc)}

    @contextmanager
    def _owner(self, mode, initialize=True):
        prior = self._marker_snapshot() if not initialize else None
        if prior is not None and prior['state'] != 'absent':
            prior = {'marker': prior, 'arm_before_launch': self._arm_snapshot(),
                     'receipt_before_launch': self._receipt_snapshot()}
        else:
            prior = None
        child = subprocess.Popen(self._command(mode, initialize), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        child._fixture_prior = prior
        try:
            yield child
        finally:
            original = sys.exc_info()[1]
            try:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.communicate(timeout=60)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.communicate(timeout=3)
            except Exception as exc:
                if original is None:
                    raise
                original.add_note(f'owner cleanup: {exc!r}')
            finally:
                for pipe in (child.stdout, child.stderr):
                    try:
                        pipe.close()
                    except OSError as exc:
                        if original is None:
                            raise
                        original.add_note(f'owner pipe cleanup: {exc!r}')

    def _no_ready(self, process, reason):
        def snapshot():
            status = process.poll()
            try:
                stderr = (os.read(process.stderr.fileno(), 4096)
                          if select.select([process.stderr], [], [], 0)[0] else b'')
                stderr = stderr.decode(errors='replace')
            except OSError as exc:
                stderr = f'unavailable ({exc})'
            marker = self._marker_snapshot()
            prior = process._fixture_prior
            if marker.get('state') == 'present':
                record = marker['value']
                if not isinstance(record, dict):
                    marker = {'state': 'unavailable', 'reason': 'invalid marker'}
                elif record.get('owner_pid') != process.pid or (prior is not None and marker == prior['marker']):
                    marker = {'state': 'absent', 'reason': 'marker is not from this owner attempt'}
            return {'exit': status if status is not None else 'running', 'stderr': stderr,
                    'current': {'marker': marker, 'liveness': self._child_identity(marker),
                                'arm_at_failure': self._arm_snapshot(),
                                'receipts_at_failure': self._receipt_snapshot()},
                    'prior': None if prior is None else {
                        **prior, 'liveness_at_failure': self._child_identity(prior['marker'])}}
        try:
            details = snapshot()
        except Exception as exc:
            details = {'diagnostic': f'unavailable ({exc!r})'}
        self.fail(f'owner did not print a ready line ({reason}): {json.dumps(details, sort_keys=True)}')

    def _ready(self, process):
        if not select.select([process.stdout], [], [], TEST_PROGRESS_S)[0]:
            self._no_ready(process, 'wait expired')
        line = process.stdout.readline().strip()
        if not line:
            self._no_ready(process, 'empty line or EOF')
        return Path(os.fsdecode(line))

    def _assert_retired(self, arm):
        idle, proof = store_layout._decode_idle_receipt(self._receipt())
        self.assertEqual((idle.lock, proof.prior_epoch), (arm.lock, arm.owner.epoch))
        with store_layout.IncumbentGuard.acquire(self.root, expected_lock=arm.lock) as guard:
            guard.verify_idle(idle, proof)

    def test_cut_first_birth_remedy_and_retry(self):
        cut = subprocess.run(self._command('real-birth-cut'), capture_output=True, timeout=60)
        self.assertEqual(cut.returncode, -signal.SIGKILL, cut.stderr)
        self.assertEqual(self._arm().phase, 'armed')
        self.assertFalse(store_layout.catalogue_path(self.root).exists())
        arm_path = self.root / store_layout._INCUMBENT
        parked = self.base / 'parked-arm'
        arm_path.rename(parked)
        unreadable = subprocess.run(self._command('real-birth'), capture_output=True, timeout=60)
        parked.rename(arm_path)
        self.assertEqual(unreadable.returncode, 1, unreadable.stderr)
        self.assertNotIn(b'Remove only', unreadable.stderr)
        refused = subprocess.run(self._command('real-birth'), capture_output=True, timeout=60)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        lines = [line for line in refused.stderr.decode().splitlines() if 'Remove only' in line]
        self.assertEqual(len(lines), 1, refused.stderr)
        self.assertIn(str(self.root), lines[0])
        self.assertNotIn(str(self.receipts.parent), lines[0])
        self.assertNotIn('birth-seal', lines[0])
        shutil.rmtree(self.root)
        self.assertTrue(self.receipts.is_dir())
        with subprocess.Popen(self._command('real-birth', project=str(uuid4())),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as owner:
            try:
                self.assertTrue(self._ready(owner).is_file())
            finally:
                owner.terminate()
                _, stderr = owner.communicate(timeout=60)
            self.assertEqual(owner.returncode, 0, stderr)
        finished = subprocess.run(self._command('real-birth'), capture_output=True, timeout=60)
        self.assertEqual(finished.returncode, 1, finished.stderr)
        self.assertNotIn(b'Remove only', finished.stderr)

    def test_cut_first_start_on_fresh_home_names_only_the_store(self):
        self.receipts.rmdir()
        self.receipts.parent.rmdir()
        cut = subprocess.run(self._command('real-birth-cut'), capture_output=True, timeout=60)
        self.assertEqual(cut.returncode, -signal.SIGKILL, cut.stderr)
        self.assertEqual(self._arm().phase, 'armed')
        before = self.receipts.stat()
        self.assertEqual(list(self.receipts.iterdir()), [])
        refused = subprocess.run(self._command('real-birth'), capture_output=True, timeout=60)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        lines = [line for line in refused.stderr.decode().splitlines() if 'Remove only' in line]
        self.assertEqual(len(lines), 1, refused.stderr)
        self.assertIn(str(self.root), lines[0])
        self.assertNotIn(str(self.receipts.parent), lines[0])
        self.assertNotIn('birth-seal', lines[0])
        shutil.rmtree(self.root)
        self.assertTrue(os.path.samestat(before, self.receipts.stat()))
        self.assertEqual(list(self.receipts.iterdir()), [])
        with subprocess.Popen(self._command('real-birth', project=str(uuid4())),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as owner:
            try:
                self.assertTrue(self._ready(owner).is_file())
                self.assertTrue(os.path.samestat(before, self.receipts.stat()))
            finally:
                owner.terminate()
                _, stderr = owner.communicate(timeout=60)
            self.assertEqual(owner.returncode, 0, stderr)

    def test_cut_birth_with_active_project_never_prints_remedy(self):
        cut = subprocess.run(self._command('real-birth-after-project'), capture_output=True,
                             timeout=60)
        self.assertEqual(cut.returncode, -signal.SIGKILL, cut.stderr)
        self.assertEqual(self._arm().phase, 'armed')
        with closing(store_layout._immutable_incumbent_read(
                store_layout.catalogue_path(self.root))) as catalogue:
            self.assertEqual(store_layout.route_state(catalogue, P), 'active')
        refused = subprocess.run(self._command('real-birth'), capture_output=True, timeout=60)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertNotIn(b'Remove only', refused.stderr)

    def test_cut_birth_with_empty_catalogue_keeps_startup_refusal(self):
        cut = subprocess.run(self._command('real-birth-empty-catalogue'), capture_output=True,
                             timeout=60)
        self.assertEqual(cut.returncode, -signal.SIGKILL, cut.stderr)
        self.assertEqual(self._arm().phase, 'armed')
        self.assertEqual(store_layout.catalogue_path(self.root).stat().st_size, 0)
        refused = subprocess.run(self._command('real-birth'), capture_output=True, timeout=60)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn(b'(startup_selection)', refused.stderr)
        self.assertNotIn(b'Remove only', refused.stderr)

    def test_later_restart_cut_never_uses_first_birth_remedy(self):
        from relay_engine import owner_start

        with self._owner('real-birth') as owner:
            self.assertTrue(self._ready(owner).is_file())
            owner.terminate()
            _, stderr = owner.communicate(timeout=60)
            self.assertEqual(owner.returncode, 0, stderr)
        old_receipt, _ = store_layout._decode_idle_receipt(self._receipt())
        with self._owner('real-birth-later-cut', initialize=False) as owner:
            _, stderr = owner.communicate(timeout=60)
            self.assertEqual(owner.returncode, 1, stderr)
        arm = self._arm()
        self.assertEqual((arm.phase, arm.store), ('armed', old_receipt.store))
        self.assertNotEqual(arm.owner.epoch, old_receipt.disposition.prior_epoch)
        # Isolate the owner witness from the route and receipt gates.
        with (patch.object(owner_start, '_no_active_birth_project', return_value=True),
              patch.object(owner_start, '_no_birth_restart_receipt', return_value=True)):
            lines = []
            owner_start._report_cut_first_birth(self.root, lines.append)
        self.assertEqual(lines, [])

    def test_cut_first_birth_with_pending_or_settled_receipt_never_prints_remedy(self):
        from relay_engine import owner_start

        cut = subprocess.run(self._command('real-birth-cut'), capture_output=True, timeout=60)
        self.assertEqual(cut.returncode, -signal.SIGKILL, cut.stderr)
        arm = self._arm()
        with store_layout.IncumbentGuard.acquire(self.root) as guard:
            proof = guard._retain('retirement', arm.store, arm.project, arm.owner.epoch,
                                  b'fixture restart receipt')
            idle = guard._idle_frame(proof.summary())
            payload = store_layout._encode_idle_receipt(idle, proof)
        name = owner_start._receipt_name(self.root, arm.project)
        for suffix in ('.pending', ''):
            with self.subTest(suffix=suffix):
                path = self.receipts / (name + suffix)
                path.touch(mode=0o600)
                try:
                    path.write_bytes(payload)
                    refused = subprocess.run(self._command('real-birth'), capture_output=True,
                                             timeout=60)
                    self.assertEqual(refused.returncode, 1, refused.stderr)
                    self.assertIn(b'(startup_selection)', refused.stderr)
                    self.assertNotIn(b'Remove only', refused.stderr)
                finally:
                    path.unlink()
        refused = subprocess.run(self._command('real-birth'), capture_output=True, timeout=60)
        self.assertIn(b'Remove only', refused.stderr)

    def test_migrated_store_never_prints_birth_remedy(self):
        from relay_engine.tests.test_store_migrate import NOW_MS, StoreMigrationCopyTests

        fixture = StoreMigrationCopyTests()
        fixture.scratch = self.base
        migrate, root, turns, _, job = fixture._cutover_fixture('migrated-remedy-control')
        _, data = fixture.checkpoint(root, job)
        migrate.cutover(root, turns, job, NOW_MS + 1, seal_root=root.parent / 'seal')
        self.assertEqual(fixture._cutover_route(turns, data['project_id']), 'active')
        self.root = root
        owner_dir = root.parent / '.adt-owner'
        owner_dir.mkdir(mode=0o700)
        (owner_dir / 'receipts').mkdir(mode=0o700)
        refused = subprocess.run(self._command('real-birth'), capture_output=True, timeout=60)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertNotIn(b'Remove only', refused.stderr)

    def test_owner_terminal_ctrl_c_reaps_and_retains(self):
        import pty

        owner, terminal = pty.fork()
        if owner == 0:
            command = self._command('normal')
            os.execv(command[0], command)
        status = None
        try:
            limit = time.monotonic() + TEST_PROGRESS_S
            output = bytearray()
            while b'/ready.json' not in output and time.monotonic() < limit:
                if select.select([terminal], [], [], 0.1)[0]:
                    try:
                        output.extend(os.read(terminal, 4096))
                    except OSError:
                        break
            self.assertIn(b'/ready.json', output)
            child = self._child_pid()
            arm = self._arm()
            self.assertEqual(os.getpgid(owner), owner)
            self.assertEqual(os.getpgid(child), child)
            os.write(terminal, b'\x03')

            def reap():
                nonlocal status
                seen, value = os.waitpid(owner, os.WNOHANG)
                if seen:
                    status = value
                    return True
                return False

            self._wait(reap)
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
            self._assert_retired(arm)
            with self.assertRaises(ProcessLookupError):
                os.kill(child, 0)
        finally:
            os.close(terminal)
            if status is None:
                os.kill(owner, signal.SIGTERM)
                try:
                    self._wait(reap)
                except (AssertionError, UnboundLocalError):
                    os.kill(owner, signal.SIGKILL)
                    os.waitpid(owner, 0)

    def test_owner_latches_stop_during_spawn(self):
        with self._owner('spawn-barrier') as owner:
            child = self._child_pid()
            owner.send_signal(signal.SIGTERM)
            owner.send_signal(signal.SIGINT)
            (self.base / 'release-spawn').touch()
            owner.communicate(timeout=60)
            self.assertEqual(len((self.base / 'forwarded').read_text().splitlines()), 1)
            with self.assertRaises(ProcessLookupError):
                os.kill(child, 0)

    def test_owner_stop_during_witness_refuses_before_arm(self):
        with self._owner('witness-barrier') as owner:
            self._wait((self.base / 'witness-pending').exists, timeout=60)
            child = self._child_pid()
            receipt = self._receipt()
            idle = self._arm()
            self.assertEqual(idle.phase, 'idle')
            owner.terminate()
            (self.base / 'release-witness').touch()
            output, error = owner.communicate(timeout=60)
            self.assertNotEqual(owner.returncode, 0, error)
            self.assertEqual(output, b'')
            self.assertFalse((self.base / 'witness-acknowledged').exists())
            self.assertEqual(self._receipt(), receipt)
            self.assertEqual(self._arm(), idle)
            with self.assertRaises(ProcessLookupError):
                os.kill(child, 0)

    def _assert_abnormal_loss_preserves_fence(self, mode='normal'):
        with self._owner(mode) as owner:
            ready = self._ready(owner)
            self.assertTrue(ready.exists())
            from relay_engine import lifecycle_paths

            store_id = json.loads(ready.read_bytes())['store_id']
            self.assertEqual(str(ready.parent), lifecycle_paths.runtime_dir(
                store_id, platform=sys.platform, environ=os.environ, home=os.environ['HOME']))
            arm = self._arm()
            if mode == 'real-birth-serving':
                served = self.base / 'served'
                self._wait(lambda: served.exists() and served.read_text())
                self.assertEqual(served.read_text(), str(arm.owner.pid))
                served.unlink()
            prior = self._receipt()
            os.kill(self._child_pid(), signal.SIGKILL)
            _, error = owner.communicate(timeout=60)
            self.assertNotEqual(owner.returncode, 0, error)
            self.assertEqual(self._arm(), arm)
            self.assertEqual(self._receipt(), prior)

    def test_owner_incomplete_exit_preserves_fence(self):
        self._assert_abnormal_loss_preserves_fence()

    def test_owner_abnormal_loss_recovers_without_checkpoint(self):
        self._assert_abnormal_loss_preserves_fence('real-birth-serving')
        prior = self._receipt()
        abandoned = self._arm()
        with self._owner('recovered-restart', False) as successor:
            self.assertTrue(self._ready(successor).exists())
            arm = self._arm()
            self.assertEqual(arm.phase, 'armed')
            self.assertNotEqual(arm.owner.epoch, abandoned.owner.epoch)
            self.assertEqual(arm.lock, abandoned.lock)
            self.assertEqual(arm.owner.pid, self._child_pid())
            served = self.base / 'served'
            self._wait(lambda: served.exists() and served.read_text())
            self.assertEqual(served.read_text(), str(arm.owner.pid))
            self.assertFalse((self.base / 'ordinary-open').exists())
            self.assertNotEqual(self._receipt(), prior)
            successor.terminate()
            _, error = successor.communicate(timeout=8)
            self.assertEqual(successor.returncode, 0, error)
        self._assert_retired(arm)

    def test_owner_clean_restart_requires_retained_exact_receipt(self):
        with self._owner('normal') as first:
            self.assertTrue(self._ready(first).exists())
            arm = self._arm()
            first.terminate()
            _, error = first.communicate(timeout=8)
            self.assertEqual(first.returncode, 0, error)
        self._assert_retired(arm)
        accepted = self._receipt()
        wrong = subprocess.run(self._command('normal', False, str(uuid4())),
                               capture_output=True, timeout=60)
        self.assertNotEqual(wrong.returncode, 0, wrong.stderr)
        self.assertEqual(self._receipt(), accepted)
        with self._owner('lost-return', False) as second:
            self.assertTrue(self._ready(second).exists())
            next_arm = self._arm()
            self.assertNotEqual(next_arm.owner.epoch, arm.owner.epoch)
            self.assertEqual(next_arm.lock, arm.lock)
            second.terminate()
            _, error = second.communicate(timeout=8)
            self.assertNotEqual(second.returncode, 0, error)
        self.assertEqual(self._receipt(), accepted)
        retry = subprocess.run(self._command('normal', False), capture_output=True, timeout=60)
        self.assertNotEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(retry.stdout, b'')

    def test_owner_retains_verified_retirement_without_ready(self):
        result = subprocess.run(self._command('pre-ready'), capture_output=True, timeout=60)
        self.assertEqual((result.returncode, result.stdout), (0, b''), result.stderr)
        idle, proof = store_layout._decode_idle_receipt(self._receipt())
        origin = json.loads(proof.evidence)['arm']
        self.assertEqual(origin['owner']['pid'], self._child_pid())
        self.assertEqual(proof.prior_epoch, origin['owner']['epoch'])
        with store_layout.IncumbentGuard.acquire(self.root, expected_lock=idle.lock) as guard:
            guard.verify_idle(idle, proof)
        self.assertFalse((self.root / lifecycle_paths._LIVE_LOCATOR).exists())
        self.assertFalse((self.base / 'ordinary-open').exists())

    def test_owner_missing_signer_reports_refusal_before_creation(self):
        result = subprocess.run(self._command('missing-signer'), capture_output=True, timeout=60)
        self.assertEqual((result.returncode, result.stdout), (1, b''), result.stderr)
        self.assertIn(b'Run adt operator install-check.', result.stderr)
        self.assertFalse(self.root.exists())
        self.assertEqual(list(self.receipts.iterdir()), [])

    def test_owner_rejects_valid_same_store_receipt_from_another_epoch_or_child(self):
        from relay_engine import owner_start

        with self._owner('normal') as first:
            self.assertTrue(self._ready(first).exists())
            first_arm = self._arm()
            first.terminate()
            _, error = first.communicate(timeout=8)
            self.assertEqual(first.returncode, 0, error)
        first_receipt = self._receipt()
        with self._owner('normal', False) as second:
            self.assertTrue(self._ready(second).exists())
            child_arm = self._arm()
            second.terminate()
            _, error = second.communicate(timeout=8)
            self.assertEqual(second.returncode, 0, error)
        current = self._receipt()
        with patch.object(store_layout, 'production_root', return_value=self.root):
            selection = owner_start.StartSelection.checked(self.root, child_arm.store, child_arm.project)
            for wrong_frame, arm in ((first_receipt, child_arm), (current, first_arm)):
                witness = owner_start.ChildEpochWitness(arm.root, arm.lock, arm.store, arm.project, arm.owner)
                with self.assertRaisesRegex(owner_start.StartupRefused, 'retirement-unproved'):
                    owner_start.retain_child_retirement(selection, wrong_frame, witness)
                self.assertEqual(self._receipt(), current)

    def test_owner_refuses_retirement_with_only_witness_project_changed(self):
        from dataclasses import replace
        from relay_engine import owner_start

        with self._owner('normal') as owner:
            self.assertTrue(self._ready(owner).exists())
            arm = self._arm()
            owner.terminate()
            _, error = owner.communicate(timeout=60)
            self.assertEqual(owner.returncode, 0, error)
        frame = self._receipt()
        with patch.object(store_layout, 'production_root', return_value=self.root):
            selection = owner_start.StartSelection.checked(self.root, arm.store, arm.project)
            witness = owner_start.ChildEpochWitness(arm.root, arm.lock, arm.store, arm.project, arm.owner)
            wrong_project = replace(witness, project=str(uuid4()))
            with self.assertRaisesRegex(owner_start.StartupRefused, 'retirement-unproved'):
                owner_start.retain_child_retirement(selection, frame, wrong_project)
            self.assertEqual(self._receipt(), frame)

    def test_owner_retention_failure_preserves_prior_receipt(self):
        from relay_engine import owner_start

        frames = []
        for initialize in (True, False):
            with self._owner('normal', initialize) as owner:
                self.assertTrue(self._ready(owner).exists())
                arm = self._arm()
                owner.terminate()
                _, error = owner.communicate(timeout=60)
                self.assertEqual(owner.returncode, 0, error)
            frames.append(self._receipt())
        prior, candidate = frames
        receipt, = self.receipts.iterdir()
        receipt.write_bytes(prior)
        original_fsync = os.fsync
        original_replace = os.replace
        fail_restore = False
        lock = self.root / store_layout._INCUMBENT_LOCK
        original_lock = lock.with_suffix('.saved')

        def replace_lock_after_publish(fd):
            if not original_lock.exists() and receipt.read_bytes() == candidate:
                lock.rename(original_lock)
                lock.touch(mode=0o600)
            original_fsync(fd)

        def reject_readback(fd):
            nonlocal fail_restore
            if not fail_restore and receipt.read_bytes() == candidate:
                fail_restore = True
                raise OSError('post-replace durability failure')
            original_fsync(fd)

        def reject_restore(src, dst, **kwargs):
            if fail_restore and dst == receipt.name:
                raise OSError('restore unavailable')
            original_replace(src, dst, **kwargs)

        witness = owner_start.ChildEpochWitness(arm.root, arm.lock, arm.store, arm.project, arm.owner)
        with patch.object(store_layout, 'production_root', return_value=self.root):
            selection = owner_start.StartSelection.checked(self.root, arm.store, arm.project)
            with (patch.object(owner_start.os, 'fsync', side_effect=replace_lock_after_publish),
                  self.assertRaisesRegex(owner_start.StartupRefused, 'retirement-unproved')):
                owner_start.retain_child_retirement(selection, candidate, witness)
            self.assertTrue(original_lock.exists())
            self.assertEqual(self._receipt(), prior)
            original_lock.replace(lock)
            with (patch.object(owner_start.os, 'fsync', side_effect=reject_readback),
                  patch.object(owner_start.os, 'replace', side_effect=reject_restore),
                  self.assertRaisesRegex(owner_start.StartupRefused, 'retirement-unproved')):
                owner_start.retain_child_retirement(selection, candidate, witness)
            self.assertTrue(fail_restore)
            self.assertIn(prior, [path.read_bytes() for path in self.receipts.iterdir()])
            with self.assertRaises(owner_start.StartupRefused):
                owner_start.read_owner_receipt(selection)
