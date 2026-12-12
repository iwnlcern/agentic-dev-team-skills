"""Normal socket and guarded page witnesses on isolated Store fixtures."""
from contextlib import closing
from dataclasses import replace
from http.client import HTTPConnection
import itertools
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from adapters import seat_record
from relay_engine import api_client, api_service, api_writer, jcs, lifecycle_state, store_layout
from relay_engine.tests import test_api_service as fixture

P = fixture.P
Q = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'


class LifecyclePageTests(unittest.TestCase):
    def setUp(self):
        fixture.runtime_home(self)
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='lc-', dir='/tmp')))
        scratch.chmod(0o700)
        home = scratch / 'home'
        temp = scratch / 'tmp'
        home.mkdir(mode=0o700)
        temp.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, {'HOME': str(home), 'TMPDIR': str(temp)}))
        self.enterContext(patch.object(tempfile, 'tempdir', str(temp)))
        self.root = scratch / 'store'
        self.tick = itertools.count(1)
        self.keys = {}
        admission = fixture.admitted_store_fixture(
            self.root, P, project_name='alpha',
            seed=lambda root: fixture.seed_service_store(root, self.keys, self.tick))
        self.service = api_service.ApiService(str(self.root), clock=lambda: next(self.tick),
                                              bridge_port=0, notifier_mode='off',
                                              admission=admission.receipt)
        self.addCleanup(self.service.stop)

    def start(self):
        self.ready = api_client.read_ready_file(self.service.start())
        fixture.wait_for_served(self.service, P)
        thread = threading.Thread(target=self.service.serve_forever)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.service.stop)
        server = self.service._bridge._server
        self.origin = server.context.advertised_origin
        session, self.csrf = server.create_session(server.launch_page._page_secret.value)
        self.cookie = f'{server.cookie_name}={session}'

    def request(self, path, args=None, *, signed_in=True):
        headers = {'Cookie': self.cookie} if signed_in else {}
        if args is not None:
            headers.update({'Origin': self.origin, 'Content-Type': 'application/json',
                            'X-ADT-CSRF': self.csrf})
        with closing(HTTPConnection(urlsplit(self.origin).netloc, timeout=3)) as conn:
            conn.request('GET' if args is None else 'POST', path,
                         None if args is None else jcs.jcs_encode(args), headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())

    def test_page_project_acts_by_id(self):
        self.start()
        code, before = self.request('/api/read/engine.status')
        self.assertEqual(code, 200, before)
        self.assertEqual(before['result']['projects'][0]['name'], 'alpha')
        with closing(store_layout.open_catalogue(self.root)) as db, db:
            db.execute("UPDATE project_routes SET name='renamed' WHERE project_id=?", (P,)).close()
            store_layout.reserve_project(db, Q, 'alpha', 2)
        with patch.object(self.service.writer, 'request_project_stop', return_value='stopped') as stop:
            code, answer = self.request('/api/op/engine.project-stop', {'project_id': P})
            self.assertEqual((code, answer.get('result')), (200, {'result': 'stopped'}))
            code, answer = self.request('/api/op/engine.project-stop', {'project_id': Q})
            self.assertNotEqual(code, 200)
            self.assertEqual(answer['error']['cause']['kind'], 'project_unknown')
            stop.assert_called_once_with(P, 'project_stop|page')

    def test_catalogue_access_refusals_do_not_look_like_unknown_projects(self):
        self.start()
        lifecycle = self.service.operation_ports['engine.project-stop'].lifecycle
        store = Mock(wraps=lifecycle.store)
        with patch.object(lifecycle, 'store', store):
            for fault in (api_writer.UndeclaredFile('catalogue binding changed'),
                          store_layout.LayoutFault('catalogue-unopenable')):
                with self.subTest(fault=type(fault).__name__):
                    store.read_catalogue.side_effect = fault
                    status, answer = self.request('/api/op/engine.project-stop', {'project_id': P})
                    self.assertEqual((status, answer['error']['code'], answer['error']['cause']['kind']),
                                     (503, 'E_API_UNAVAILABLE', 'runtime_not_ready'))
            store.request_project_stop.assert_not_called()

    def test_catalogue_binding_refusal_does_not_arm_engine_stop(self):
        self.start()
        lifecycle = self.service.operation_ports['engine.stop'].lifecycle
        store = Mock(wraps=lifecycle.store)
        store.submit_declared.side_effect = api_writer.UndeclaredFile('catalogue binding changed')
        with patch.object(lifecycle, 'store', store):
            status, answer = self.request('/api/op/engine.stop', {})
        self.assertEqual((status, answer['error']['code'], answer['error']['cause']['kind']),
                         (503, 'E_API_UNAVAILABLE', 'runtime_not_ready'))
        self.assertFalse(self.service.is_stopping())
        self.assertIsNotNone(self.service._listener)
        with closing(store_layout.open_catalogue_readonly(self.root)) as db:
            self.assertEqual(store_layout.open_stops(db), [])

    def test_project_acts_wire_names(self):
        self.start()
        for mode, value in (('stop', 'stopped'), ('start', 'started')):
            with patch.object(self.service.writer, f'request_project_{mode}', return_value=value) as write:
                code, value_body = self.request(f'/api/op/engine.project-{mode}', {'project_id': P})
                self.assertEqual((code, value_body.get('result')), (200, {'result': value}))
                self.assertEqual(self.request(f'/api/op/engine.project_{mode}', {'project_id': P})[0], 403)
                with closing(fixture.Connection(self.ready.socket)) as native:
                    self.assertEqual(native.call(f'engine.project_{mode}', {'project_id': P})['error']
                                     ['cause']['kind'], 'invalid_envelope')
                write.assert_called_once_with(P, f'project_{mode}|page')

    def test_stop_times_rfc3339(self):
        self.start()
        with closing(store_layout.open_catalogue(self.root)) as db, db:
            store_layout.record_stop(db, 'project', P, by='project_stop|terminal')
        for synthetic in (None, '2001-02-03T04:05:06.789+00:00'):
            if synthetic is not None:
                with closing(store_layout.open_catalogue(self.root)) as db, db:
                    store_layout.record_start(db, 'project', P, by='project_start|terminal')
                    with patch.object(store_layout, 'datetime') as fixture_clock:
                        fixture_clock.now.return_value.isoformat.return_value = synthetic
                        store_layout.record_stop(db, 'project', P, by='project_stop|terminal')
            with closing(store_layout.open_catalogue_readonly(self.root)) as db:
                stored = store_layout.open_stops(db)
                with closing(fixture.Connection(self.ready.socket)) as conn:
                    result = conn.call('engine.status', {})['result']
                expected = synthetic if synthetic is not None else stored[0].stopped_at[:-6] + 'Z'
                self.assertEqual(result['projects'], [{'project_id': P, 'name': 'alpha',
                                 'state': 'stopped', 'stopped_since': expected}])
                self.assertEqual(store_layout.open_stops(db), stored)

    def test_probe_connects_then_reads_engine_status(self):
        self.start()
        with closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)) as bare:
            bare.settimeout(3)
            bare.connect(self.ready.socket)
            bare.sendall(fixture.frame('engine.status', {}, 1))
            self.assertEqual(fixture.response(bare)['error']['cause']['kind'], 'handshake_required')
        with closing(fixture.Connection(self.ready.socket)) as native:
            self.assertEqual(native.call('service.status', {})['error']['cause']['kind'], 'unknown_operation')
            key = self.keys['planner']
            identified = native.call('seat.identify', key)['result']
            with seat_record.transaction('codex', 'lifecycle', home=self.root.parent / 'home') as tx:
                tx.write(identified['seat_id'], identified['seat_address'], identified['project_id'])
                self.assertIn('result', native.call('session.sign-in', dict(
                    key, host='codex', host_session_id='lifecycle', operation_key='lifecycle')))
            rejected = native.call('engine.project-stop', {'project_id': P})
            self.assertEqual(rejected['error']['cause']['kind'], 'not_signed_in')
        ready = replace(self.ready, build_id='0' * 64)
        seen = []
        original = self.service._dispatch

        def observe(state, request, **kwargs):
            seen.append((state.connection_id, request.op))
            return original(state, request, **kwargs)

        with patch.object(self.service, '_dispatch', side_effect=observe):
            result = lifecycle_state.probe_ready_status(ready, deadline=time.monotonic() + 1.0)
        self.assertEqual(result.outcome, 'answered')
        self.assertEqual(result.status['state'], 'running')
        self.assertEqual(result.build_id, self.ready.build_id)
        self.assertEqual(seen, [(seen[0][0], 'protocol.connect'), (seen[0][0], 'engine.status')])

    def test_read_allowlist_closed(self):
        self.start()
        self.assertEqual(self.request('/api/read/engine.status', signed_in=False)[0], 403)
        self.assertEqual(self.request('/api/read/engine.status')[0], 200)
        self.assertEqual(self.request('/api/read/engine.unknown')[0], 403)
        self.assertEqual(self.request('/api/read/engine.stop')[0], 403)
