"""Private launch page and the actual adt Console parser."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
from pathlib import Path
import os
import re
import runpy
import shlex
import socket
import stat
import subprocess
import sys
import tempfile
import time
from threading import Event, Thread, get_ident
from types import SimpleNamespace
from urllib.parse import urlsplit
import unittest
from unittest.mock import ANY, Mock, patch

from relay_engine import (
    adt_cli, api_client, api_operator_bridge, jcs, lifecycle_paths, lifecycle_state, store_layout, submit,
)

from relay_engine.tests import test_api_service as service_fixture
from relay_engine.operator_queue.notifier import DeliveryCancelled, NotifierIssueUnavailable


TEST_PROGRESS_S = 30

_PREFIX = b'<!doctype html><meta name="referrer" content="no-referrer"><meta http-equiv="refresh" content="0;url='
_SUFFIX = b'">'
_HINT = 'If the page did not open, run adt console open --print and paste the address.\n'

_READY_UNAVAILABLE = (
    'The Store for this ready file is unavailable for Console. If it is still starting, '
    'wait a moment and run this command again. Otherwise check the operator launch terminal for the refusal.\n'
)
_READY_PAGE_FAULT = 'The Console launch page could not be opened.\n'


def load_launcher():
    path = Path(__file__).resolve().parents[2] / 'adt'
    with patch.object(adt_cli, 'main', create=True):
        # A neutral run name exposes definitions without running a guarded main.
        try:
            return runpy.run_path(str(path), run_name='adt_launch_fixture')
        except SystemExit:
            # The pre-Task 2 launcher calls main unconditionally.
            return {}


class TestOperatorBridgeLaunch(unittest.TestCase):
    def test_notifier_launch_uses_closed_paths_and_rechecks_configured_file(self):
        launcher = load_launcher()
        child = Mock()
        child.wait.return_value = child.poll.return_value = 0
        popen = Mock(return_value=child)
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / 'terminal-notifier'
            path.touch()
            deliver = launcher['make_deliver'](str(path), stopping=lambda: False, issue=popen)
            for name, executable in (
                ('osascript', '/usr/bin/osascript'), ('notify-send', '/usr/bin/notify-send'),
                ('terminal-notifier', str(path)),
            ):
                suffix = ['--', r'\literal argument']
                deliver([name, *suffix])
                popen.assert_called_with([executable, *suffix], expires_at=ANY, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            popen.reset_mock()
            other = path.with_name('other')
            path.rename(other)
            path.symlink_to(other)
            for name in ('none', str(path), 'terminal-notifier'):
                with self.assertRaises(launcher['DeliverRefused']):
                    deliver([name, '--'])
            popen.assert_not_called()

    def fixture(self):
        temporary = tempfile.TemporaryDirectory(prefix='launch ')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        root.chmod(0o700)
        self.page = root / 'open.html'
        self.ready = root / 'ready.json'
        self.ready.write_text(json.dumps({
            'format': 'adt-ready-v1', 'socket': str(root / 'api.sock'),
            'store_id': 'fixture-store', 'build_id': 'b' * 64,
            'schema_digest': 'c' * 64, 'pid': os.getpid(),
        }))
        self.ready.chmod(0o600)
        self.now = 0
        owner = get_ident()
        self.dispatch = Mock(side_effect=AssertionError('application dispatch'))
        self.backend = Mock(side_effect=AssertionError('discovery backend'))
        bridge = api_operator_bridge._new_operator_bridge(
            port=0, run_id='fixture-run', store_id='fixture-store',
            clock_ms=lambda: self.now if get_ident() == owner else 0,
            dispatch=self.dispatch, supervisor_post=None, open_backend=self.backend,
            runtime_dir=root)
        self.addCleanup(bridge.stop)
        self.origin = bridge.start()
        return bridge

    def test_bridge_bind_makes_no_name_lookup(self):
        forbidden = AssertionError('loopback bind must not look up a name')
        with patch.multiple(socket,
                            getfqdn=Mock(side_effect=forbidden),
                            gethostbyaddr=Mock(side_effect=forbidden),
                            gethostbyname=Mock(side_effect=forbidden)):
            with self.assertRaisesRegex(AssertionError, 'loopback bind must not look up a name'):
                with HTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler):
                    self.fail('the standard bind did not exercise the resolver')
            bridge = self.fixture()
            address = urlsplit(self.origin)
            self.assertEqual(address.hostname, '127.0.0.1')
            self.assertEqual(bridge._server.server_name, '127.0.0.1')
            self.assertEqual(bridge._server.server_port, address.port)
            connection = HTTPConnection(address.hostname, address.port, timeout=2)
            self.addCleanup(connection.close)
            connection.request('GET', '/')
            with connection.getresponse() as response:
                self.assertEqual(response.status, 200)
                response.read()

    def test_bridge_start_with_slow_resolver(self):
        def slow_lookup(_host):
            time.sleep(5)
            return 'localhost'

        with patch.object(socket, 'getfqdn', side_effect=slow_lookup):
            started = time.monotonic()
            with HTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler):
                self.assertGreaterEqual(time.monotonic() - started, 5)
            started = time.monotonic()
            self.fixture()
            self.assertLess(time.monotonic() - started, 4, 'bridge startup waited for DNS')

    def page_bytes(self):
        contents = self.page.read_bytes()
        self.assertTrue(contents.startswith(_PREFIX) and contents.endswith(_SUFFIX))
        address = contents[len(_PREFIX):-len(_SUFFIX)]
        prefix = self.origin.encode('ascii') + b'/#launch='
        self.assertTrue(address.startswith(prefix))
        secret = address[len(prefix):]
        self.assertTrue(re.fullmatch(rb'[A-Za-z0-9_-]{43}', secret) is not None)
        return contents, address.decode('ascii'), secret.decode('ascii')

    def test_staged_offer_loses_to_ingress_while_existing_claim_can_win(self):
        launcher = load_launcher()
        gate, writer = os.pipe()
        os.set_blocking(gate, False)
        try:
            owner = launcher['_NotifierCustodian'].__new__(launcher['_NotifierCustodian'])
            owner._disabled = False
            owner._ticket = None
            owner._number = 0
            owner._channel = Mock()
            observed = []

            def ingress():
                observed.append(owner._ticket)
                return True

            owner._stopping = ingress
            note = SimpleNamespace(item_id='item', revision=1)
            with self.assertRaises(DeliveryCancelled):
                owner.offer(note, ['synthetic'])
            self.assertEqual(observed, [[1, 'item', 1]])
            self.assertIsNone(owner._ticket)
            owner._channel.send.assert_not_called()

            # The pipe is still open. A previously admitted ticket can claim.
            issue = Mock(return_value='issued')
            self.assertEqual(launcher['_claimed_call'](gate, Event(), ['synthetic'], issue), 'issued')
            issue.assert_called_once_with(['synthetic'])
        finally:
            os.close(gate)
            os.close(writer)

    def test_known_cancellation_during_final_read_prevents_issue(self):
        launcher = load_launcher()
        reader, writer = os.pipe()
        os.set_blocking(reader, False)
        cancelled = Event()
        original = os.read
        count = 0

        def check(fd, size):
            nonlocal count
            count += 1
            if count == 2:
                cancelled.set()
            return original(fd, size)

        issue = Mock()
        try:
            with patch.object(os, 'read', side_effect=check):
                self.assertEqual(launcher['_claimed_call'](reader, cancelled, ['synthetic'], issue), 'refused')
            issue.assert_not_called()
        finally:
            os.close(reader)
            os.close(writer)

    def test_malformed_custodian_result_retains_ticket(self):
        launcher = load_launcher()
        owner = launcher['_NotifierCustodian'].__new__(launcher['_NotifierCustodian'])
        owner._disabled = False
        owner._ticket = None
        owner._number = 0
        owner._epoch = 'epoch'
        owner._stopping = lambda: False
        owner._channel = Mock()
        owner._channel.receive.return_value = {'epoch': 'epoch', 'ticket': [1, 'item', 1], 'outcome': []}
        with self.assertRaises(NotifierIssueUnavailable):
            owner.offer(SimpleNamespace(item_id='item', revision=1), ['synthetic'])
        self.assertTrue(owner._disabled)
        self.assertEqual(owner._ticket, [1, 'item', 1])
        self.assertEqual(owner._channel.send.call_count, 1)

    def test_claimed_worker_keeps_one_late_invocation_and_does_not_renew_grace(self):
        launcher = load_launcher()
        gate, writer = os.pipe()
        os.set_blocking(gate, False)
        paused, resume, cancelled = Event(), Event(), Event()
        child = Mock()
        child.poll.return_value = None
        child.wait.side_effect = [subprocess.TimeoutExpired('synthetic', 0), -9]
        issues = []

        def delayed_popen(argv, **kwargs):
            paused.set()
            self.assertTrue(resume.wait(7))
            issues.append(argv)
            return child

        try:
            with (patch.object(subprocess, 'Popen', side_effect=delayed_popen),
                  ThreadPoolExecutor(1) as pool):
                result = pool.submit(launcher['_launch_notification'], gate, cancelled, [None], ['synthetic'])
                try:
                    self.assertTrue(paused.wait(1))
                    os.close(writer)
                    writer = None
                    cancelled.set()
                    self.assertEqual(issues, [])
                    time.sleep(4.05)
                finally:
                    resume.set()
                self.assertEqual(result.result(1), 'unknown')
            self.assertEqual(issues, [['synthetic']])
            child.terminate.assert_called_once()
            child.kill.assert_called_once()
            self.assertEqual(child.wait.call_args_list, [unittest.mock.call(timeout=0), unittest.mock.call()])
        finally:
            os.close(gate)
            if writer is not None:
                os.close(writer)

    def test_claimed_worker_checks_pipe_again_immediately_before_issue(self):
        launcher = load_launcher()
        gate, writer = os.pipe()
        os.set_blocking(gate, False)
        observed = Event()
        issue = Mock()
        calls = []
        original = os.read

        def retire_after_claim(fd, count):
            calls.append(fd)
            if len(calls) == 1:
                try:
                    return original(fd, count)
                finally:
                    os.close(writer)
            return original(fd, count)

        try:
            with patch.object(os, 'read', side_effect=retire_after_claim):
                launch = launcher.get('_claimed_call')
                self.assertIsNotNone(launch)
                self.assertEqual(launch(gate, observed, ['inert'], issue), 'refused')
            self.assertEqual(calls, [gate, gate])
            issue.assert_not_called()
        finally:
            os.close(gate)
            if not calls:
                os.close(writer)

    def test_notifier_unavailable_or_expired_before_fixture_issue(self):
        launcher = load_launcher()
        stopping = Mock(return_value=False)
        with self.assertRaises(NotifierIssueUnavailable):
            launcher['make_deliver'](None, stopping=stopping)(['notify-send'])
        stopping.assert_not_called()
        issue = Mock()
        offered, release = Event(), Event()

        def fixture_issuer(argv, *, expires_at, **kwargs):
            offered.set()
            release.wait(5)
            if time.monotonic() >= expires_at:
                raise NotifierIssueUnavailable()
            return issue(argv, **kwargs)

        deliver = launcher['make_deliver'](None, stopping=stopping, issue=fixture_issuer)
        with ThreadPoolExecutor(1) as pool:
            receipt = pool.submit(deliver, ['notify-send'])
            try:
                self.assertTrue(offered.wait(1))
                # The fixture backend reads no STOP flag across the issue deadline.
                time.sleep(3.05)
                self.assertFalse(receipt.done())
            finally:
                release.set()
            with self.assertRaises(NotifierIssueUnavailable):
                receipt.result(1)
        issue.assert_not_called()

    def test_notifier_fixture_parent_owns_child_with_delayed_issue_return(self):
        launcher = load_launcher()
        issued, release, stopped = Event(), Event(), Event()
        children = []

        def fixture_issuer(_argv, *, expires_at, **kwargs):
            self.assertLess(time.monotonic(), expires_at)
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], **kwargs)
            children.append(child)
            issued.set()
            release.wait(8)
            return child

        deliver = launcher['make_deliver'](None, stopping=stopped.is_set, issue=fixture_issuer)
        foreground = subprocess.Popen([sys.executable, '-c', 'import threading; threading.Event().wait()'])
        try:
            with ThreadPoolExecutor(1) as pool:
                result = pool.submit(deliver, ['notify-send'])
                try:
                    self.assertTrue(issued.wait(TEST_PROGRESS_S))
                    self.assertIsNone(children[0].poll())
                    started = time.monotonic()
                    stopped.set()
                    foreground.terminate()
                    foreground.wait(timeout=TEST_PROGRESS_S)
                    # Park the native return beyond the original foreground budget.
                    time.sleep(max(0, started + 4.05 - time.monotonic()))
                    self.assertIsNone(children[0].poll())
                    self.assertFalse(result.done())
                finally:
                    release.set()
                with self.assertRaises(DeliveryCancelled):
                    result.result(2)
            child, = children
            self.assertIsNotNone(child.returncode)
            with self.assertRaises(ChildProcessError):
                os.waitpid(child.pid, os.WNOHANG)
            self.assertGreater(time.monotonic() - started, 4)
            print(json.dumps({'inert_child_pid': child.pid, 'parent_reaped': True,
                              'fixture_foreground_exited': True, 'return_after_original_H': True}))
        finally:
            if foreground.poll() is None:
                foreground.kill()
                foreground.wait(timeout=TEST_PROGRESS_S)
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=2)


    def test_launch_once_and_bounded(self):
        self.assertTrue(hasattr(api_operator_bridge.OperatorBridge, 'consume_launch'),
                        'missing Task 2 launch page state')
        bridge = self.fixture()
        _, _, first = self.page_bytes()
        self.now = 59999
        bridge._server.launch_page.refresh()
        self.assertTrue(self.page_bytes()[2] == first)
        self.now = 60000
        bridge._server.launch_page.refresh()
        _, _, second = self.page_bytes()
        self.assertTrue(first != second)
        self.now = 89999
        self.assertTrue(bridge.consume_launch(first))
        self.assertFalse(bridge.consume_launch(first))
        self.assertTrue(self.page_bytes()[2] not in (first, second))
        self.assertTrue(bridge.consume_launch(second))
        self.assertFalse(bridge.consume_launch(second))
        _, _, current = self.page_bytes()
        self.now += 91000
        self.assertFalse(bridge.consume_launch(current))
        self.assertTrue(self.page_bytes()[2] != current)
        self.dispatch.assert_not_called()
        self.backend.assert_not_called()
        bridge.stop()
        self.assertFalse(self.page.exists())

    def test_console_open_without_item_argv_holds_no_secret(self):
        launcher = load_launcher()
        self.assertIn('console_open', launcher, 'missing Task 2 console_open')
        self.fixture()
        console_open = launcher['console_open']
        content, url, secret = self.page_bytes()
        self.assertEqual(stat.S_IMODE(self.page.stat().st_mode), 0o600)
        for platform, expected in (('darwin', ['/usr/bin/open', '--', str(self.page.absolute())]),
                                   ('linux', ['xdg-open', str(self.page.absolute())])):
            with self.subTest(platform=platform), patch.object(os.sys, 'platform', platform):
                opened = []
                def opener(argv):
                    opened.append(argv)
                    return subprocess.CompletedProcess(argv, 0)
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(console_open(str(self.ready), print_only=False, run=opener), 0)
                self.assertEqual(len(opened), 1)
                self.assertTrue(opened[0] == expected, 'opener requires only the absolute page path')
                self.assertFalse(any(secret in arg for arg in opened[0]))
                self.assertTrue(out.getvalue() == _HINT)
        forbidden = Mock(side_effect=AssertionError('opener on print or refusal'))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(console_open(str(self.ready), print_only=True, run=forbidden), 0)
        self.assertTrue(out.getvalue() == url + '\n', 'print must emit exactly the fragment URL')

        info = self.page.stat()
        actual_fstat = os.fstat
        def wrong_owner(fd):
            status = actual_fstat(fd)
            if status.st_ino == info.st_ino and status.st_dev == info.st_dev:
                return SimpleNamespace(st_mode=status.st_mode, st_uid=os.getuid()+1,
                                       st_dev=status.st_dev, st_ino=status.st_ino)
            return status
        with patch.object(os, 'fstat', side_effect=wrong_owner), redirect_stderr(io.StringIO()):
            self.assertEqual(console_open(str(self.ready), print_only=False, run=forbidden), 1)

        self.page.chmod(0o644)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(console_open(str(self.ready), print_only=False, run=forbidden), 1)
            self.page.unlink()
            self.page.mkdir(mode=0o700)
            self.assertEqual(console_open(str(self.ready), print_only=False, run=forbidden), 1)
            self.page.rmdir()
            sibling = self.page.with_name('target')
            sibling.write_bytes(content)
            sibling.chmod(0o600)
            self.page.symlink_to(sibling)
            self.assertEqual(console_open(str(self.ready), print_only=True, run=forbidden), 1)
            self.page.unlink()
            self.page.write_bytes(b'invalid page')
            self.page.chmod(0o600)
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(console_open(str(self.ready), print_only=True, run=forbidden), 1)
            self.assertEqual(out.getvalue(), '')
            self.ready.unlink()
            self.assertEqual(console_open(str(self.ready), print_only=False, run=forbidden), 1)
        forbidden.assert_not_called()

    def test_open_html_bytes_and_rename(self):
        self.assertTrue(hasattr(api_operator_bridge.OperatorBridge, 'consume_launch'),
                        'missing Task 2 launch page state')
        bridge = self.fixture()
        old, url, _ = self.page_bytes()
        self.assertTrue(old == _PREFIX + url.encode('ascii') + _SUFFIX)
        self.assertEqual(stat.S_IMODE(self.page.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.page.parent.stat().st_mode), 0o700)

        replace = os.replace
        publications = []
        with self.page.open('rb') as old_reader:
            def trace_rename(source, destination, **kwargs):
                destination_name = Path(destination)
                self.assertEqual(destination_name.name, 'open.html')
                self.assertTrue(self.page.read_bytes() == old, 'old page changed before rename')
                fd = os.open(source, os.O_RDONLY, dir_fd=kwargs.get('src_dir_fd'))
                with os.fdopen(fd, 'rb') as new_reader:
                    self.assertEqual(stat.S_IMODE(os.fstat(new_reader.fileno()).st_mode), 0o600)
                    candidate = new_reader.read()
                replace(source, destination, **kwargs)
                self.assertTrue(self.page.read_bytes() == candidate)
                publications.append(candidate)
            with patch.object(os, 'replace', side_effect=trace_rename):
                self.now = 60000
                bridge._server.launch_page.refresh()
            self.assertTrue(old_reader.read() == old, 'open reader must see the complete old page')
        self.assertEqual(len(publications), 1)
        new, url, _ = self.page_bytes()
        self.assertTrue(new == publications[0] == _PREFIX + url.encode('ascii') + _SUFFIX)
        self.assertTrue(new != old)

    def test_console_open_argv_holds_no_secret(self):
        _, selected = self.selected_store_fixture()
        ready = self.ready_paths[selected]
        page = ready.with_name('open.html')
        item = '01900000-0000-7000-8000-000000000001'
        invocation = self.opener

        for platform, expected in (('darwin', ['/usr/bin/open', '--', str(page)]),
                                   ('linux', ['xdg-open', str(page)])):
            with self.subTest(platform=platform):
                invocation.reset_mock()
                # Change the launcher's platform view only, not native peer checks.
                console_open = load_launcher()['console_open']
                system = SimpleNamespace(platform=platform, stderr=io.StringIO())
                with patch.dict(console_open.__globals__, {'sys': system}), redirect_stdout(io.StringIO()):
                    client = lifecycle_paths.ready_target(str(ready), keep_client=True).client
                    self.assertEqual(console_open(str(ready), print_only=False, run=invocation,
                                                  item_id=item, client=client), 0)
                invocation.assert_called_once_with(expected)
                fragment = api_operator_bridge._read_launch_url(page.read_bytes()).split('#launch=', 1)[1]
                secret, _ = fragment.split('&item=', 1)
                self.assertTrue(all(secret not in arg and item not in arg for arg in expected))

    def test_open_at_writes_item_fragment(self):
        bridge = self.fixture()
        old = self.page.read_bytes()
        item = '01900000-0000-7000-8000-000000000001'
        with self.assertRaisesRegex(ValueError, 'invalid_item_id'):
            bridge.open_at(item.replace('-7000-', '-4000-'))
        self.assertEqual(self.page.read_bytes(), old)
        self.assertEqual(bridge.open_at(item), str(self.page.absolute()))
        content = self.page.read_bytes()
        self.assertTrue(content != old)
        self.assertTrue(content.endswith(b'&item=' + item.encode('ascii') + _SUFFIX))
        self.assertEqual(stat.S_IMODE(self.page.stat().st_mode), 0o600)
        self.assertFalse(any(self.page.parent.glob('.open-*')))

    def test_console_group_extends(self):
        launcher = load_launcher()
        self.assertIn('console_group', launcher, 'missing Task 2 console_group')
        group = launcher['console_group']
        order = []
        def extra(sp):
            order.append(sp)
            sp.add_parser('list').set_defaults(handler=lambda _args: 7)
        def observe(sp):
            order.append(sp)
            self.assertIn('open', sp.choices)
            self.assertIn('list', sp.choices)
        extension = group((extra, observe))
        self.assertEqual(extension.name, 'console')
        parser = adt_cli._parser((extension,))
        self.assertEqual(len(order), 2)
        self.assertIs(order[0], order[1])
        opened = parser.parse_args(['console', 'open', '--ready', 'fixture', '--print'])
        self.assertTrue(callable(opened.handler))
        self.assertEqual((opened.ready, opened.print_only), ('fixture', True))
        self.assertEqual(parser.parse_args(['console', 'list']).handler(None), 7)
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                parser.parse_args(['list'])
            self.assertEqual(error.exception.code, 2)
            with self.assertRaises(SystemExit) as error:
                adt_cli._parser((group(),)).parse_args(['console', 'list'])
            self.assertEqual(error.exception.code, 2)
        with self.assertRaises((argparse.ArgumentError, ValueError)):
            adt_cli._parser((group((lambda sp: sp.add_parser('open'),)),))

    def selected_store_fixture(self, *, bridge_port=0, queue_ready=False):
        temporary = tempfile.TemporaryDirectory(prefix='co-', dir='/tmp')
        self.addCleanup(temporary.cleanup)
        workspace = Path(temporary.name).resolve()
        home = workspace / 'home'
        home.mkdir(mode=0o700)
        env = patch.dict(os.environ, {'HOME': str(home), 'XDG_RUNTIME_DIR': ''})
        env.start()
        self.addCleanup(env.stop)
        password_home = patch.object(submit, '_home', return_value=str(home))
        password_home.start()
        self.addCleanup(password_home.stop)
        production = store_layout.production_root()
        selected = workspace / 'selected store'

        self.ready_paths = {}
        self.urls = {}
        self.serving_threads = []
        identities = set()
        from relay_engine.api_service import ApiService

        for root in (production, selected):
            root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with patch.object(submit, '_home', return_value=str(workspace)):
                admission = service_fixture.admitted_store_fixture(root, service_fixture.P, project_name='console')
                identities.add(admission.idle.store)
                service = ApiService(str(root), clock=lambda: 0, bridge_port=bridge_port,
                                     notifier_mode='off', admission=admission.receipt)
                ready = Path(service.start())
                if queue_ready:
                    service.operation_ports['queue.allows'].runtime.ready = True
            loop = Thread(target=service.serve_forever)
            loop.start()
            self.serving_threads.append(loop)
            self.addCleanup(loop.join, 5)
            self.addCleanup(service.stop)
            self.ready_paths[root] = ready
            if bridge_port is not None:
                origin = json.loads(ready.read_bytes())['bridge_origin']
                page = ready.with_name('open.html').read_bytes()
                self.assertTrue(page.startswith(_PREFIX + origin.encode() + b'/#launch='))
                self.assertTrue(page.endswith(_SUFFIX))
                self.urls[root] = page[len(_PREFIX):-len(_SUFFIX)].decode('ascii')
        self.assertEqual(len(identities), 2)
        self.opener = Mock(return_value=SimpleNamespace(returncode=0))
        with patch.object(subprocess, 'run', self.opener):
            self.group = load_launcher()['console_group']()
        return production, selected

    def invoke_console(self, *argv):
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            try:
                status = adt_cli.main(['console', 'open', *argv], groups=(self.group,))
            except SystemExit as exit_status:
                status = exit_status.code
        return status, stdout.getvalue(), stderr.getvalue()

    def held_ready_fixture(self):
        from relay_engine.api_service import ApiService

        temporary = tempfile.TemporaryDirectory(prefix='cr-', dir='/tmp')
        self.addCleanup(temporary.cleanup)
        workspace = Path(temporary.name).resolve()
        home = workspace / 'home'
        home.mkdir(mode=0o700)
        env = patch.dict(os.environ, {'HOME': str(home), 'XDG_RUNTIME_DIR': ''})
        env.start()
        self.addCleanup(env.stop)
        root = workspace / 'store'
        with patch.object(submit, '_home', return_value=str(workspace)):
            admission = service_fixture.admitted_store_fixture(root, service_fixture.P, project_name='console')
        hold = Event()
        hold.set()
        admits = ApiService._admits
        admission_patch = patch.object(ApiService, '_admits',
                                       lambda service: not hold.is_set() and admits(service))
        admission_patch.start()
        self.addCleanup(admission_patch.stop)
        service = ApiService(str(root), clock=lambda: 0, bridge_port=0,
                             notifier_mode='off', admission=admission.receipt)
        self.addCleanup(service.stop)
        ready = Path(service.start())
        origin = json.loads(ready.read_bytes())['bridge_origin']

        def release():
            hold.clear()
            loop = Thread(target=service.serve_forever)
            self.addCleanup(loop.join, 5)
            self.addCleanup(service.stop)
            loop.start()

        self.opener = Mock(return_value=SimpleNamespace(returncode=0))
        with patch.object(subprocess, 'run', self.opener):
            self.group = load_launcher()['console_group']()
        return ready, origin, release

    @contextmanager
    def ready_probe_witness(self, path):
        records = []
        results = []
        base = socket.socket

        class RecordingSocket(base):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.events = []

            def connect(self, address):
                if address == path:
                    records.append(self.events)
                try:
                    outcome = super().connect(address)
                except OSError:
                    self.events.append(('connect', 'error'))
                    raise
                self.events.append(('connect', 'ok'))
                return outcome

            def settimeout(self, value):
                self.events.append(('timeout', value))
                return super().settimeout(value)

            def sendall(self, data, *args):
                self.events.append(('sendall', data))
                return super().sendall(data, *args)

            def recv(self, *args):
                try:
                    data = super().recv(*args)
                except TimeoutError:
                    self.events.append(('recv', 'timeout'))
                    raise
                self.events.append(('recv', 'data' if data else 'empty'))
                return data

        with ExitStack() as stack:
            stack.enter_context(patch.object(socket, 'socket', RecordingSocket))
            resolve = getattr(lifecycle_paths, 'ready_target', None)
            if resolve is not None:
                def record(ready_path, **options):
                    result = resolve(ready_path, **options)
                    results.append(result)
                    return result

                stack.enter_context(patch.object(lifecycle_paths, 'ready_target', record))
            yield records, results

    def assert_ready_probe_request(self, records):
        self.assertEqual(len(records), 1)
        events, = records
        self.assertEqual([value for kind, value in events if kind == 'connect'], ['ok'])
        sent, = [value for kind, value in events if kind == 'sendall']
        self.assertEqual(int.from_bytes(sent[:4], 'big'), len(sent) - 4)
        self.assertEqual(json.loads(sent[4:])['op'], 'protocol.connect')
        timeouts = [value for kind, value in events if kind == 'timeout']
        self.assertTrue(timeouts)
        self.assertTrue(all(0 < value <= 0.5 for value in timeouts))
        return [value for kind, value in events if kind == 'recv']

    def assert_ready_identity_fault(self, results):
        self.assertEqual(len(results), 1)
        result, = results
        self.assertIsInstance(result, lifecycle_paths.ConsoleTargetUnavailable)
        self.assertEqual(result.reason, 'identity_unavailable')
        return result.identity_fault

    def assert_ready_refusal(self, status, output, error, words=_READY_UNAVAILABLE):
        self.assertEqual(status, 1)
        self.assertFalse(output)
        self.assertEqual(error, words)
        self.opener.assert_not_called()

    def assert_held_ready_refusal(self, ready, *options):
        path = json.loads(ready.read_bytes())['socket']
        with self.ready_probe_witness(path) as (records, results):
            status, output, error = self.invoke_console('--ready', str(ready), *options)
        if not options and status == 0:
            self.assertEqual(self.opener.call_count, 1)
        self.assert_ready_refusal(status, output, error)
        self.assertEqual(self.assert_ready_probe_request(records), ['timeout'])
        self.assertIsInstance(self.assert_ready_identity_fault(results), api_client.EndpointUnavailable)

    def test_console_open_ready_print_refuses_inside_start_window(self):
        ready, origin, _ = self.held_ready_fixture()
        connection = HTTPConnection(urlsplit(origin).netloc, timeout=2)
        self.addCleanup(connection.close)
        connection.request('GET', '/')
        # Inspect the first response byte so a reset after a status line cannot
        # be confused with an unadmitted connection that never sent a response.
        try:
            first_byte = connection.sock.recv(1)
        except ConnectionResetError:
            print('held bridge GET: connection reset before status')
        else:
            self.assertEqual(first_byte, b'', 'held bridge must not send an HTTP response')
            print('held bridge GET: end of stream before status')
        self.assert_held_ready_refusal(ready, '--print')

    def test_console_open_ready_opening_refuses_inside_start_window(self):
        ready, _, _ = self.held_ready_fixture()
        self.assert_held_ready_refusal(ready)

    def test_console_open_ready_after_release(self):
        ready, origin, release = self.held_ready_fixture()
        release()
        status, output, error = self.invoke_console('--ready', str(ready), '--print')
        self.assertEqual(status, 0)
        self.assertFalse(error)
        self.opener.assert_not_called()
        launch = urlsplit(output.rstrip('\n'))
        self.assertEqual(f'{launch.scheme}://{launch.netloc}', origin)
        self.assertEqual(launch.path, '/')
        self.assertTrue(launch.fragment.startswith('launch='))
        connection = HTTPConnection(launch.netloc, timeout=2)
        self.addCleanup(connection.close)
        connection.request('GET', launch.path)
        with connection.getresponse() as response:
            self.assertEqual(response.status, 200)
            response.read()
        status, output, error = self.invoke_console('--ready', str(ready))
        self.assertEqual((status, output, error), (0, _HINT, ''))
        page = str(ready.with_name('open.html'))
        argv = ['/usr/bin/open', '--', page] if sys.platform == 'darwin' else ['xdg-open', page]
        self.opener.assert_called_once_with(argv)

    @contextmanager
    def ready_variant(self, path, data):
        with path.open('x') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(data, stream)
        try:
            yield path
        finally:
            path.unlink()

    def test_console_open_ready_endpoint_refusals(self):
        production, selected = self.selected_store_fixture()
        ready = self.ready_paths[selected]
        live = json.loads(ready.read_bytes())
        other_store = json.loads(self.ready_paths[production].read_bytes())['store_id']
        with tempfile.TemporaryDirectory(prefix='rs-', dir='/tmp') as temporary, ExitStack() as stack:
            private = Path(temporary).resolve()
            stale_socket = str(private / 'api.sock')
            child = stack.enter_context(subprocess.Popen(['/bin/sleep', '30']))
            stack.callback(child.terminate)
            cases = (
                ('refused', private / 'ready.json', dict(live, socket=stale_socket)),
                ('absent', private / 'ready.json', dict(live, socket=stale_socket)),
                ('wrong_process', ready.with_name('wrong-process.json'), dict(live, pid=child.pid)),
                ('foreign', ready.with_name('foreign.json'), dict(live, store_id=other_store)),
            )
            for case, path, data in cases:
                if case == 'refused':
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as bound:
                        bound.bind(stale_socket)
                elif case == 'absent':
                    Path(stale_socket).unlink()
                with self.ready_variant(path, data):
                    api_client.read_ready_file(str(path))
                    for options in (('--print',), ()):
                        with self.subTest(case=case, options=options):
                            self.opener.reset_mock()
                            with self.ready_probe_witness(data['socket']) as (records, results):
                                status, output, error = self.invoke_console('--ready', str(path), *options)
                            self.assert_ready_refusal(status, output, error)
                            fault = self.assert_ready_identity_fault(results)
                            if case == 'foreign':
                                self.assertIn('data', self.assert_ready_probe_request(records))
                                self.assertIsInstance(fault, api_client.EndpointUnavailable)
                                self.assertEqual(fault.outcome, 'endpoint_mismatch')
                            else:
                                self.assertEqual(len(records), 1)
                                events, = records
                                stage = 'ok' if case == 'wrong_process' else 'error'
                                self.assertEqual([value for kind, value in events if kind == 'connect'], [stage])
                                self.assertFalse(any(kind == 'sendall' for kind, _ in events))
                                self.assertIsInstance(fault, ValueError if case == 'wrong_process' else OSError)

    def test_console_open_ready_file_faults_keep_page_words(self):
        _, selected = self.selected_store_fixture()
        ready = self.ready_paths[selected]
        other_schema = json.loads(ready.read_bytes())
        other_schema['schema_digest'] = ('a' if other_schema['schema_digest'][0] != 'a' else 'b') + (
            other_schema['schema_digest'][1:])
        with self.ready_variant(ready.with_name('other-schema.json'), other_schema) as mismatch:
            api_client.read_ready_file(str(mismatch))
            paths = (ready.with_name('missing.json'), mismatch)
            observed = []
            for path in paths:
                for options in (('--print',), ()):
                    with self.subTest(path=path.name, options=options):
                        self.opener.reset_mock()
                        with self.ready_probe_witness(other_schema['socket']) as (records, _):
                            status, output, error = self.invoke_console('--ready', str(path), *options)
                        self.assert_ready_refusal(status, output, error, _READY_PAGE_FAULT)
                        self.assertEqual(records, [])
                        observed.append(path)
            # A command red must not be obscured by any direct call of the new helper.
            if observed == [path for path in paths for _ in range(2)]:
                for path in paths:
                    with self.subTest(helper=path.name):
                        with self.ready_probe_witness(other_schema['socket']) as (records, results):
                            lifecycle_paths.ready_target(str(path))
                        self.assertEqual(records, [])
                        result, = results
                        self.assertIsInstance(result, lifecycle_paths.ReadyFileInvalid)
                        self.assertIsInstance(result.fault, api_client.LocalRefusal)

    def test_console_open_without_item_unchanged(self):
        production, selected = self.selected_store_fixture()
        with patch.object(lifecycle_paths, 'console_target', wraps=lifecycle_paths.console_target) as resolve:
            status, output, error = self.invoke_console('--store-root', str(selected))
            self.assertEqual(status, 0, 'selected Store requires the --store-root selector')
            self.assertTrue(output == _HINT and not error)
            resolve.assert_called_once_with(str(selected))
            page = str(self.ready_paths[selected].with_name('open.html'))
            expected = ['/usr/bin/open', '--', page] if os.sys.platform == 'darwin' else ['xdg-open', page]
            self.assertEqual(self.opener.call_count, 1)
            self.assertTrue(self.opener.call_args.args == (expected,), 'opener must receive only the page path')
            resolve.reset_mock()
            self.opener.reset_mock()
            status, output, error = self.invoke_console('--print')
            self.assertEqual(status, 0)
            self.assertTrue(output == self.urls[production] + '\n' and not error)
            resolve.assert_called_once_with(str(production))
            resolve.reset_mock()
            status, output, error = self.invoke_console('--ready', str(self.ready_paths[selected]), '--print')
            self.assertEqual(status, 0)
            self.assertTrue(output == self.urls[selected] + '\n' and not error)
            resolve.assert_not_called()
            self.opener.assert_not_called()
            status, output, error = self.invoke_console(
                '--store-root', str(selected), '--ready', str(self.ready_paths[production]))
            self.assertEqual(status, 2)
            self.assertTrue(not output and 'not allowed with argument' in error)
            resolve.assert_not_called()
            self.opener.assert_not_called()

    def test_console_open_selects_store(self):
        production, selected = self.selected_store_fixture()
        item = '01900000-0000-7000-8000-000000000001'
        original = api_client.ApiClient._discover
        observed = []

        def discovery(client, ready, **options):
            observed.append((client, ready.path, ready.store_id))
            return original(client, ready, **options)

        call = api_client.ApiClient.call
        handed = []

        def request(client, op, args):
            handed.append((client, op, args))
            return call(client, op, args)

        for expected, selector in (
            (selected, ('--store-root', str(selected))),
            (selected, ('--ready', str(self.ready_paths[selected]))),
            (production, ()),
        ):
            with self.subTest(selector=selector), patch.object(api_client.ApiClient, '_discover', discovery), \
                    patch.object(api_client.ApiClient, 'call', request):
                observed.clear()
                handed.clear()
                status, output, error = self.invoke_console(*selector, '--item', item, '--print')
                self.assertEqual(status, 0, error)
                self.assertTrue(output.endswith('&item=' + item + '\n'))
                client, path, store = observed[0]
                self.assertEqual(observed, [(client, str(self.ready_paths[expected]),
                                             store_layout.read_store_id(str(expected)))])
                self.assertEqual(handed, [(client, 'console.open-at', {'item_id': item})])
                self.opener.assert_not_called()

    def test_open_at_outcomes_mapped(self):
        self.fixture()
        item = '01900000-0000-7000-8000-000000000001'
        open_console = load_launcher()['console_open']
        cases = (
            (api_client.ApiErrorValue('E_API_UNAVAILABLE', '', {}, ''),
             f'The engine refused item {item} (E_API_UNAVAILABLE). Nothing was opened.\n'),
            (api_client.EndpointUnavailable('endpoint_mismatch'),
             'The engine for this store could not be reached (endpoint_mismatch). Nothing was opened.\n'),
            (api_client.LocalRefusal('ready_file_invalid'),
             'The engine for this store could not be reached (ready_file_invalid). Nothing was opened.\n'),
            ({'path': str(self.page.parent.parent / 'open.html')},
             'The engine answered with an unexpected file. Nothing was opened.\n'),
        )
        for answer, expected in cases:
            with self.subTest(answer=answer):
                client, opener = Mock(), Mock()
                if isinstance(answer, Exception):
                    client.call.side_effect = answer
                else:
                    client.call.return_value = answer
                with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                    status = open_console(str(self.ready), print_only=False, run=opener,
                                          item_id=item, client=client)
                self.assertEqual((status, out.getvalue(), err.getvalue()), (1, '', expected))
                client.call.assert_called_once_with('console.open-at', {'item_id': item})
                opener.assert_not_called()

    def test_selector_client_closed(self):
        self.fixture()
        item = '01900000-0000-7000-8000-000000000001'
        open_console = load_launcher()['console_open']
        for answer in ({'path': str(self.page)}, api_client.ApiErrorValue('E_API_UNAVAILABLE', '', {}, ''),
                       api_client.EndpointUnavailable('unknown'), RuntimeError('witness')):
            with self.subTest(answer=answer):
                client = Mock()
                if isinstance(answer, Exception):
                    client.call.side_effect = answer
                else:
                    client.call.return_value = answer
                with ExitStack() as stack:
                    stack.enter_context(redirect_stderr(io.StringIO()))
                    stack.enter_context(redirect_stdout(io.StringIO()))
                    if isinstance(answer, RuntimeError):
                        stack.enter_context(self.assertRaisesRegex(RuntimeError, 'witness'))
                    open_console(str(self.ready), print_only=True, item_id=item, client=client)
                client.close.assert_called_once_with()

    def test_open_at_single_connection(self):
        from relay_engine.api_service import ApiService

        _, selected = self.selected_store_fixture()
        ready = self.ready_paths[selected]
        item = '01900000-0000-7000-8000-000000000001'
        read_request = ApiService._read_request
        exchanges = {}

        def observe(service, peer, state):
            request = read_request(service, peer, state)
            operation = getattr(request, 'op', None)
            if Path(service.socket_path) == ready.with_name('api.sock') and operation:
                exchanges.setdefault(peer, []).append(operation)
            return request

        for selector in (('--store-root', str(selected)), ('--ready', str(ready))):
            with self.subTest(selector=selector):
                exchanges.clear()
                with patch.object(ApiService, '_read_request', observe):
                    status, output, error = self.invoke_console(*selector, '--item', item, '--print')
                self.assertEqual(status, 0, error)
                self.assertEqual(list(exchanges.values()), [['protocol.connect', 'console.open-at']])
                self.assertTrue(output.endswith('&item=' + item + '\n'))
                self.opener.assert_not_called()

    def test_open_at_invalid_item_refused_before_bridge(self):
        _, selected = self.selected_store_fixture()
        path = self.ready_paths[selected]
        page = path.with_name('open.html')
        before = page.read_bytes()
        item = '01900000-0000-4000-8000-000000000001'
        with patch.object(api_operator_bridge.OperatorBridge, 'open_at') as publish:
            status, output, error = self.invoke_console('--ready', str(path), '--item', item)
        self.assertEqual((status, output), (1, ''))
        self.assertRegex(error, rf'^The engine refused item {item} \(E_API_[A-Z_]+\)\. Nothing was opened\.\n$')
        publish.assert_not_called()
        self.opener.assert_not_called()
        self.assertEqual(page.read_bytes(), before)

    def test_open_at_without_bridge_refused(self):
        _, selected = self.selected_store_fixture(bridge_port=None)
        item = '01900000-0000-7000-8000-000000000001'
        path = self.ready_paths[selected]
        status, output, error = self.invoke_console('--ready', str(path), '--item', item)
        self.assertEqual(status, 1)
        self.assertFalse(output)
        self.assertEqual(error, f'The engine refused item {item} (E_API_UNAVAILABLE). Nothing was opened.\n')
        self.assertFalse(path.with_name('open.html').exists())
        self.opener.assert_not_called()

    def test_open_at_selection_refusals(self):
        production, selected = self.selected_store_fixture()
        ready = self.ready_paths[selected]
        item = '01900000-0000-7000-8000-000000000001'
        from relay_engine.api_service import ApiService

        live = json.loads(ready.read_bytes())
        socket_path = live['socket']
        explicit = ('--ready', str(ready))
        store = ('--store-root', str(selected))
        store_refusal = (
            'The selected Store is unavailable for Console. Check the operator launch terminal '
            f'for the refusal. When the Store is eligible, run adt engine run --store-root '
            f'{shlex.quote(str(selected))} --project-id PROJECT with its selected project ID.\n'
        )
        original_connection = ApiService._connection
        original_read = ApiService._read_request

        def check(selector, status_expected, text_expected, dial_path, dials, accepted, requests):
            peers, ops = [], []
            appeared = Event()

            def connection(service, peer, state=None):
                if Path(service.socket_path) == ready.with_name('api.sock'):
                    peers.append(peer)
                    appeared.set()
                return original_connection(service, peer, state)

            def read(service, peer, state):
                request = original_read(service, peer, state)
                if peer in peers and getattr(request, 'op', None):
                    ops.append(request.op)
                return request

            with patch.object(ApiService, '_connection', connection), patch.object(
                    ApiService, '_read_request', read), self.ready_probe_witness(dial_path) as (records, _):
                status, output, error = self.invoke_console(*selector, '--item', item)
                if accepted:
                    self.assertTrue(appeared.wait(2), 'no accepted connection')
            self.assertEqual((status, output), (status_expected, ''))
            if status_expected == 2:
                self.assertIn(text_expected, error)
            else:
                self.assertEqual(error, text_expected)
            self.assertEqual([v for events in records for k, v in events if k == 'connect'], dials)
            self.assertEqual(len(peers), accepted)
            self.assertEqual(ops, requests)
            self.opener.assert_not_called()
            self.assertTrue(all(loop.is_alive() for loop in self.serving_threads))

        check(('--store-root', str(production), *explicit), 2,
              'not allowed with argument', socket_path, [], 0, [])
        check(('--ready', str(ready.with_name('missing.json'))), 1, _READY_PAGE_FAULT, socket_path, [], 0, [])
        with self.ready_variant(ready.with_name('other-schema.json'), dict(live, schema_digest='d' * 64)) as path:
            check(('--ready', str(path)), 1, _READY_PAGE_FAULT, socket_path, [], 0, [])
        with self.ready_variant(ready.with_name('foreign.json'), dict(live, store_id=store_layout.read_store_id(
                str(production)))) as path:
            check(('--ready', str(path)), 1, _READY_UNAVAILABLE, socket_path, ['ok'], 1, ['protocol.connect'])
        with patch.object(lifecycle_paths, '_peer_pid', return_value=os.getpid() + 1):
            check(explicit, 1, _READY_UNAVAILABLE, socket_path, ['ok'], 1, [])
        with tempfile.TemporaryDirectory(prefix='bd-', dir='/tmp') as directory:
            stale_socket = str(Path(directory).resolve() / 'api.sock')
            with self.ready_variant(Path(directory).resolve() / 'ready.json', dict(live, socket=stale_socket)) as path:
                check(('--ready', str(path)), 1, _READY_UNAVAILABLE, stale_socket, ['error'], 0, [])

        for diagnostic in (lifecycle_state.HeldProbeOutcome('verified', lifecycle_state.HeldDiagnosticObservation(
                'a' * 32, 'b' * 64, 'c' * 64, ('catalogue_unopenable',))),
                           lifecycle_state.HeldProbeOutcome('invalid_unavailable')):
            with patch.object(lifecycle_state, 'probe_held_diagnostic', return_value=diagnostic):
                check(store, 75, store_refusal, socket_path, [], 0, [])

        read_metadata = lifecycle_paths._read_metadata
        for change in ('arm', 'lock', 'runtime', 'socket', 'ready', 'schema', 'aligned_schema', 'recheck'):
            reads = 0

            def metadata(directory, name, limit):
                nonlocal reads
                data = read_metadata(directory, name, limit)
                if name != lifecycle_paths._LIVE_LOCATOR:
                    return data
                reads += 1
                if change == 'arm':
                    return dict(data, arm=dict(data['arm'], phase='idle'))
                if change == 'lock':
                    return data
                if change in ('runtime', 'socket', 'ready'):
                    return dict(data, **{change: [0, 0]})
                if change in ('schema', 'aligned_schema') or (change == 'recheck' and reads == 2):
                    return dict(data, schema='d' * 64)
                return data

            expected = {'aligned_schema': (['ok'], 1, []), 'recheck': (['ok'], 1, ['protocol.connect'])}
            with self.subTest(change=change), ExitStack() as guards:
                guards.enter_context(patch.object(lifecycle_paths, '_read_metadata', metadata))
                if change == 'aligned_schema':
                    read_ready = api_client.read_ready_file
                    guards.enter_context(patch.object(api_client, 'read_ready_file',
                        side_effect=lambda path: replace(read_ready(path), schema_digest='d' * 64)))
                if change == 'lock':
                    selector_thread = get_ident()
                    owned_inode = store_layout._owned_inode
                    lock_identity = owned_inode((selected / store_layout._INCUMBENT_LOCK).lstat())

                    def selector_lock(info, *, directory=False):
                        identity = owned_inode(info, directory=directory)
                        # The service threads and Store writer must see the real identity.
                        if get_ident() == selector_thread and not directory and identity == lock_identity:
                            return (0, 0)
                        return identity

                    guards.enter_context(patch.object(store_layout, '_owned_inode', selector_lock))
                check(store, 1, store_refusal, socket_path, *expected.get(change, ([], 0, [])))

    def test_standing_allows_use_session_and_csrf(self):
        from relay_engine import api_xproject, xproject
        from relay_engine.tests.test_queue_terminal_acts import standing_allow_frame_over_cap

        _, selected = self.selected_store_fixture(queue_ready=True)
        origin, launch = self.urls[selected].split('/#launch=')
        host = urlsplit(origin).netloc
        headers = {'Host': host, 'Origin': origin, 'Sec-Fetch-Site': 'same-origin',
                   'Content-Type': 'application/json'}

        def request(method, path, payload=None, **more):
            with ExitStack() as stack:
                connection = HTTPConnection(host, timeout=4)
                stack.callback(connection.close)
                connection.request(method, path,
                    None if payload is None else jcs.jcs_encode(payload), headers | more)
                answer = connection.getresponse()
                return answer.status, dict(answer.getheaders()), json.loads(answer.read())

        calls = {
            'queue.allows': {},
            'queue.revoke': dict(sender_project_id='s', receiver_project_id='r',
                expected_allow_revision='1', expected_restore_job='', apply_key='test'),
        }
        frame, producer = standing_allow_frame_over_cap()
        with patch.object(api_xproject, 'current_allows', return_value=producer) as read, patch.object(
                api_xproject, 'xproject_revoke',
                return_value=xproject.ApplyOutcome('applied', 'receipt', None)) as revoke:
            for op, args in calls.items():
                self.assertEqual(request('POST', '/api/op/' + op, args)[0], 403)
            status, reply_headers, reply = request('POST', '/api/session', {'launch': launch})
            self.assertEqual(status, 200)
            headers['Cookie'] = reply_headers['Set-Cookie'].split(';', 1)[0]
            token = reply['csrf_token']
            for op, args in calls.items():
                self.assertEqual(request('POST', '/api/op/' + op, args,
                                         **{'X-ADT-CSRF': 'wrong'})[0], 403)
                for path in ('/api/read/', '/api/op/'):
                    self.assertEqual(request('GET', path + op, **{'X-ADT-CSRF': token})[0], 403)
            read.assert_not_called()
            revoke.assert_not_called()
            expected = {'queue.allows': frame, 'queue.revoke': {'kind': 'applied'}}
            for op, args in calls.items():
                status, _, body = request('POST', '/api/op/' + op, args,
                                           **{'X-ADT-CSRF': token})
                self.assertEqual(status, 200, body.get('error'))
                self.assertEqual(body.get('result'), expected[op])
            read.assert_called_once()
            revoke.assert_called_once()
            self.assertEqual(revoke.call_args.kwargs['surface'], 'page')

    def test_read_allowlist_closed(self):
        _, selected = self.selected_store_fixture()
        ready = self.ready_paths[selected]
        page = ready.with_name('open.html')
        item = '01900000-0000-7000-8000-000000000001'
        launch_url = self.urls[selected]
        origin, launch = launch_url.split('/#launch=')
        headers = {'Host': urlsplit(origin).netloc, 'Origin': origin, 'Sec-Fetch-Site': 'same-origin'}

        def request(path, payload=None):
            with ExitStack() as stack:
                connection = HTTPConnection(headers['Host'], timeout=4)
                stack.callback(connection.close)
                connection.request('GET' if payload is None else 'POST', path,
                                   None if payload is None else jcs.jcs_encode(payload), headers)
                response = connection.getresponse()
                return response.status, dict(response.getheaders()), response.read()

        headers['Content-Type'] = 'application/json'
        status, result, _ = request('/api/session', {'launch': launch})
        self.assertEqual(status, 200)
        headers['Cookie'] = result['Set-Cookie'].split(';', 1)[0]
        status, _, _ = request('/api/session')
        self.assertEqual(status, 200)
        page.unlink()
        rotations, refusals = [], []
        original_rotate = api_operator_bridge._LaunchPage._rotate
        original_refuse = api_operator_bridge._RequestHandler._refuse

        def record(launch_page, *args, **kwargs):
            rotations.append(True)
            return original_rotate(launch_page, *args, **kwargs)

        def refuse(handler, reason):
            refusals.append(reason)
            return original_refuse(handler, reason)

        route = '/api/read/console.open-at?item_id=' + item
        with patch.object(api_operator_bridge._LaunchPage, '_rotate', record), patch.object(
                api_operator_bridge._RequestHandler, '_refuse', refuse):
            status, _, _ = request(route)
        self.assertEqual(status, 403)
        self.assertEqual(refusals, ['route'])
        self.assertEqual(rotations, [])
        self.assertFalse(page.exists())

        # Admit just this name to prove the rest of the real request reaches open-at.
        with patch.object(api_operator_bridge, '_PAGE_READS', api_operator_bridge._PAGE_READS | {'console.open-at'}):
            status, _, _ = request(route)
        self.assertEqual(status, 200)
        self.assertTrue(page.read_bytes().endswith(b'&item=' + item.encode('ascii') + _SUFFIX))

    def test_console_open_selected_store_refusals(self):
        _, selected = self.selected_store_fixture()
        missing = selected.with_name('missing catalogue')
        missing.mkdir(mode=0o700)
        pages = {p.with_name('open.html'): p.with_name('open.html').read_bytes()
                 for p in self.ready_paths.values()}
        diagnostic = lifecycle_state.HeldDiagnosticObservation(
            'a' * 32, 'b' * 64, 'c' * 64, ('catalogue_unopenable',))

        def refusal(root, status_expected, *, held=None, fault=None):
            root = str(root)
            observed = []
            real_resolve = lifecycle_paths.console_target
            def trace(candidate):
                result = real_resolve(candidate)
                observed.append(result)
                return result
            with ExitStack() as guards:
                resolve = guards.enter_context(patch.object(
                    lifecycle_paths, 'console_target', side_effect=trace))
                key = guards.enter_context(patch.object(api_client, 'read_key_file'))
                client = guards.enter_context(patch.object(api_client.ApiClient, 'open'))
                read = guards.enter_context(patch.object(api_client, 'read_ready_file'))
                # The loader captures imports and the opener at definition time.
                with patch.object(subprocess, 'run', self.opener):
                    self.group = load_launcher()['console_group']()
                if held is not None:
                    probe = guards.enter_context(patch.object(
                        lifecycle_state, 'probe_held_diagnostic', return_value=held))
                    identity = guards.enter_context(patch.object(store_layout, 'read_store_id'))
                status, output, error = self.invoke_console('--store-root', root, '--print')
                self.assertEqual(status, status_expected, 'ordinary caller must map the selected Store refusal')
                resolve.assert_called_once_with(root)
                if fault is not None:
                    self.assertEqual(observed[0].reason, 'identity_unavailable')
                    local = observed[0].identity_fault
                    self.assertEqual(getattr(local, 'cause', str(local)), fault)
                    self.assertNotIn(repr(local), error)
                if held is not None:
                    probe.assert_called_once_with(root)
                    identity.assert_not_called()
                self.assertEqual(output, '')
                self.assertIn('Check the operator launch terminal for the refusal.', error)
                command = f'adt engine run --store-root {shlex.quote(root)} --project-id PROJECT'
                self.assertIn(command, error)
                read.assert_not_called()
                key.assert_not_called()
                client.assert_not_called()
                self.opener.assert_not_called()
                self.assertTrue(all(path.read_bytes() == before for path, before in pages.items()))

        refusal(selected, 75, held=lifecycle_state.HeldProbeOutcome('verified', diagnostic))
        for kind in ('invalid_unavailable', 'timed_out'):
            refusal(selected, 75, held=lifecycle_state.HeldProbeOutcome(kind))
        refusal(missing, 1, fault="[Errno 2] No such file or directory: '.adt-store-live.json'")
        directory = self.ready_paths[selected].parent
        directory.chmod(0o755)
        try:
            refusal(selected, 1, fault='diagnostic_metadata_unsafe')
        finally:
            directory.chmod(0o700)
